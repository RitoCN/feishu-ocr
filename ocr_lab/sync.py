"""Read-only Feishu export and atomic refresh of the local master workbook."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

from openpyxl import load_workbook

from .master import MASTER_NAME, SHEET_NAME

SHEET_XML = "xl/worksheets/sheet1.xml"
POLL_SECONDS = 5
TIMEOUT_SECONDS = 300
RETRY_LIMIT = 3
DEFAULT_BASE_URL = "https://ocnlt4yry748.feishu.cn/base/XzlJb9nhNaPiPksBDVkcXKa7nSh"
SHEET_DATA_RE = re.compile(r"(<sheetData\b[^>]*>)(.*?)(</sheetData>)", re.DOTALL)
ROW_RE = re.compile(r"<row\b[^>]*>.*?</row>", re.DOTALL)


class SyncError(RuntimeError):
    pass


def _log(stage: str, started: float, detail: str = "", root: Path | None = None) -> None:
    message = f"总表同步：{stage}；耗时 {time.monotonic() - started:.1f} 秒{detail}"
    print(message, flush=True)
    if root is not None:
        try:
            directory = root / "输出数据" / "日志"
            directory.mkdir(parents=True, exist_ok=True)
            with (directory / "总表同步.log").open("a", encoding="utf-8") as stream:
                stream.write(datetime.now().astimezone().isoformat(timespec="seconds") + " " + message + "\n")
        except OSError:
            pass


def _source_url() -> str:
    url = os.environ.get("LARK_BASE_URL", DEFAULT_BASE_URL).strip()
    path = urlparse(url)
    if path.scheme != "https" or not re.search(r"/(?:base|bitable)/[^/?#]+", path.path):
        raise SyncError("请由管理员配置 LARK_BASE_URL 为目标飞书多维表格链接")
    return url


def _source_token(url: str) -> str:
    return re.search(r"/(?:base|bitable)/([^/?#]+)", urlparse(url).path).group(1)


def _cli(argv: list[str], timeout: float = 90) -> dict:
    env = os.environ.copy()
    env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
    env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"
    executable = shutil.which("lark-cli")
    if not executable:
        raise SyncError("未找到 lark-cli，请联系管理员安装和配置")
    program = [executable]
    if Path(executable).suffix.lower() in {".cmd", ".bat"}:
        node = shutil.which("node")
        script = Path(executable).parent / "node_modules" / "@larksuite" / "cli" / "scripts" / "run.js"
        if not node or not script.is_file():
            raise SyncError("lark-cli 启动脚本不完整，请联系管理员重新安装")
        program = [node, str(script)]
    try:
        result = subprocess.run([*program, *argv], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", env=env, timeout=timeout)
    except FileNotFoundError as exc:
        raise SyncError("未找到 lark-cli，请联系管理员安装和配置") from exc
    except subprocess.TimeoutExpired as exc:
        raise _Retryable("飞书网络等待超时", 5) from exc
    raw = result.stdout if result.returncode == 0 else result.stderr
    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SyncError("飞书命令返回无效 JSON") from exc
    if result.returncode == 0:
        if envelope.get("ok") is True:
            return envelope.get("data") or {}
        if "ok" not in envelope:  # auth commands return their data directly.
            return envelope
    error = envelope.get("error") or {}
    category = str(error.get("type", ""))
    code = str(error.get("code", ""))
    message = str(error.get("message") or "")
    if (category in {"rate_limit", "network", "network_error", "transport"} or
            code == "99991400" or (code == "9499" and "too many" in message.lower())):
        details = error.get("details") if isinstance(error.get("details"), dict) else {}
        wait = (error.get("retry_after_seconds") or error.get("retry_after") or
                details.get("retry_after_seconds") or details.get("retry_after") or
                (60 if code in {"99991400", "9499"} else 5))
        try:
            if error.get("retry_after_ms") or details.get("retry_after_ms"):
                wait = float(error.get("retry_after_ms") or details.get("retry_after_ms")) / 1000
            wait = max(60 if code in {"99991400", "9499"} else 1, float(wait))
        except (TypeError, ValueError):
            wait = 60
        ticket = error.get("ticket") or details.get("ticket") or envelope.get("ticket")
        if not ticket:
            hint = str(error.get("hint") or "")
            found = re.search(r"--ticket(?:\s+|=)[\"']?([A-Za-z0-9_-]+)", hint)
            ticket = found.group(1) if found else None
        raise _Retryable("飞书网络或限流错误" + (f"（代码 {code}）" if code else ""), wait, ticket)
    if category in {"authorization", "authentication"} or code in {"99991679", "1069902"}:
        raise SyncError("飞书授权或操作权限失效，请点击“登录飞书”重新授权，或联系管理员" + (f"（代码 {code}）" if code else ""))
    raise SyncError("飞书命令失败" + (f"（代码 {code}）" if code else ""))


class _Retryable(Exception):
    def __init__(self, message: str, wait: float, ticket: str | None = None):
        super().__init__(message)
        self.wait = wait
        self.ticket = ticket


def _with_retry(argv: list[str], deadline: float) -> dict:
    for attempt in range(RETRY_LIMIT + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SyncError("飞书导出等待超过五分钟")
        try:
            return _cli(argv, timeout=min(90, remaining))
        except _Retryable as exc:
            # The export shortcut may have created a task before its internal polling hit a limit.
            # Keep that ticket instead of submitting a second export.
            if argv[:2] == ["drive", "+export"] and exc.ticket:
                raise
            if attempt == RETRY_LIMIT or time.monotonic() + exc.wait > deadline:
                raise SyncError(f"飞书网络或限流错误，重试失败：{exc}") from exc
            time.sleep(exc.wait)
    raise AssertionError("unreachable")


def login_status() -> str:
    try:
        data = _cli(["auth", "status", "--json", "--verify"])
        user = (data.get("identities") or {}).get("user") or {}
        if (user.get("status") in {"ready", "active", "logged_in", "authenticated"}
                and user.get("verified") is not False
                and user.get("tokenStatus") not in {"expired", "invalid"}):
            return "已登录飞书：" + str(user.get("userName") or "当前用户")
        return "飞书未登录或授权已失效"
    except (SyncError, _Retryable):
        return "飞书状态不可用"


def login() -> tuple[str, str]:
    data = _cli(["auth", "login", "--domain", "base", "--domain", "drive", "--no-wait", "--json"])
    url = data.get("verification_url") or data.get("verification_uri_complete")
    if not url:
        raise SyncError("飞书登录未返回授权地址")
    device_code = data.get("device_code")
    if not device_code:
        raise SyncError("飞书登录未返回设备授权码")
    return str(url), str(device_code)


def complete_login(device_code: str) -> None:
    _cli(["auth", "login", "--device-code", device_code, "--json"], timeout=300)


def _export(url: str, directory: Path, deadline: float) -> Path:
    name = "feishu-master.xlsx"
    args = ["drive", "+export", "--url", url, "--file-extension", "xlsx",
            "--file-name", name, "--output-dir", directory.name, "--as", "user"]
    wait_before_poll = POLL_SECONDS
    try:
        data = _with_retry(args, deadline)
    except _Retryable as exc:
        data = {"ticket": exc.ticket}
        wait_before_poll = max(POLL_SECONDS, exc.wait)
    target = directory / name
    if target.is_file():
        return target
    ticket = data.get("ticket")
    token = data.get("source_token") or data.get("token") or _source_token(url)
    if not ticket:
        raise SyncError("导出未返回任务编号或 XLSX 文件")
    while time.monotonic() < deadline:
        time.sleep(min(wait_before_poll, max(0, deadline - time.monotonic())))
        wait_before_poll = POLL_SECONDS
        data = _with_retry(["drive", "+task_result", "--scenario", "export",
                            "--ticket", str(ticket), "--file-token", str(token), "--as", "user"], deadline)
        if data.get("failed"):
            raise SyncError("飞书导出任务失败")
        if data.get("ready"):
            file_token = data.get("file_token")
            if not file_token:
                raise SyncError("飞书导出任务完成但缺少文件 token")
            _with_retry(["drive", "+export-download", "--file-token", str(file_token),
                         "--file-name", name, "--output-dir", directory.name, "--as", "user"], deadline)
            if target.is_file():
                return target
            raise SyncError("飞书导出下载后找不到 XLSX 文件")
    raise SyncError("飞书导出等待超过五分钟")


def _read_rows(path: Path, required: list[str]) -> list[dict[str, object]]:
    try:
        workbook = load_workbook(path, read_only=True, data_only=True)
    except (OSError, zipfile.BadZipFile, ValueError, ET.ParseError, KeyError) as exc:
        raise SyncError("下载的 XLSX 文件损坏") from exc
    try:
        if SHEET_NAME not in workbook.sheetnames:
            raise SyncError(f"导出文件中没有工作表“{SHEET_NAME}”")
        sheet = workbook[SHEET_NAME]
        sheet.reset_dimensions()  # Feishu may export a stale, truncated dimension.
        rows = sheet.iter_rows(values_only=True)
        headers = [str(value).strip() if value is not None else "" for value in next(rows, ())]
        missing = [name for name in required if headers.count(name) != 1]
        if missing:
            raise SyncError("导出字段缺失或重复：" + "、".join(missing))
        positions = {name: headers.index(name) for name in required}
        records = []
        for row in rows:
            item = {name: row[index] if index < len(row) else None for name, index in positions.items()}
            if any(value is not None and str(value).strip() for value in item.values()):
                records.append(item)
        if not records:
            raise SyncError("导出工作表没有非空记录，已停止同步")
        return records
    except (IndexError, ValueError, ET.ParseError, zipfile.BadZipFile, KeyError) as exc:
        raise SyncError("导出工作表数据损坏") from exc
    finally:
        workbook.close()


def _value_cell(cell: ET.Element, value: object) -> None:
    cell.attrib.pop("t", None)
    for child in list(cell):
        cell.remove(child)
    if value is None or value == "":
        return
    if isinstance(value, (datetime, date)):
        cell.set("t", "d")
        ET.SubElement(cell, "v").text = value.isoformat()
    elif isinstance(value, bool):
        cell.set("t", "b")
        ET.SubElement(cell, "v").text = "1" if value else "0"
    elif isinstance(value, (int, float)):
        ET.SubElement(cell, "v").text = str(value)
    else:
        text = str(value)
        if any(ord(char) < 32 and char not in "\t\n\r" for char in text):
            raise SyncError("飞书数据包含 Excel 不允许的控制字符")
        cell.set("t", "inlineStr")
        element = ET.SubElement(ET.SubElement(cell, "is"), "t")
        if text != text.strip():
            element.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        element.text = text


def _build_sheet(original: bytes, headers: list[str], records: list[dict[str, object]]) -> bytes:
    source = original.decode("utf-8")
    match = SHEET_DATA_RE.search(source)
    if not match:
        raise SyncError("模板缺少数据区")
    original_rows = ROW_RE.findall(match.group(2))
    if len(original_rows) < 2:
        raise SyncError("模板缺少数据行样式")
    new_rows = [original_rows[0]]
    for number, record in enumerate(records, 2):
        row = ET.fromstring(original_rows[number - 1] if number <= len(original_rows) else original_rows[1])
        row.set("r", str(number))
        row.set("spans", "1:37")
        by_column = {re.match(r"[A-Z]+", cell.get("r", "")).group(): cell for cell in row.findall("c")}
        for column, name in enumerate(headers, 1):
            letter = _letter(column)
            cell = by_column.get(letter)
            if cell is None:
                cell = ET.Element("c")
                row.append(cell)
            cell.set("r", f"{letter}{number}")
            _value_cell(cell, None if name == "复核状态" else record.get(name))
        row[:] = sorted(row, key=lambda cell: _column(cell.get("r", "A")))
        new_rows.append(ET.tostring(row, encoding="unicode", short_empty_elements=True))
    last = len(records) + 1
    if last > 1048576:
        raise SyncError("飞书记录超过 Excel 行数上限")
    source = source[:match.start(2)] + "".join(new_rows) + source[match.end(2):]
    source = re.sub(r'(<dimension\b[^>]*\bref=")[^"]+', lambda m: m.group(1) + f"A1:AK{last}", source, count=1)

    def validation(match: re.Match[str]) -> str:
        tag = match.group(0)
        def resize(reference: re.Match[str]) -> str:
            parts = []
            for part in reference.group(1).split():
                column = re.fullmatch(r"([A-Z]+)2(?::[A-Z]+\d+)?", part)
                parts.append(f"{column.group(1)}2:{column.group(1)}{max(2, last)}" if column else part)
            return 'sqref="' + " ".join(parts) + '"'
        return re.sub(r'\bsqref="([^"]+)"', resize, tag)

    source = re.sub(r"<dataValidation\b[^>]*>", validation, source)
    return source.encode("utf-8")


def _letter(number: int) -> str:
    result = ""
    while number:
        number, digit = divmod(number - 1, 26)
        result = chr(65 + digit) + result
    return result


def _column(coord: str) -> int:
    result = 0
    for char in re.match(r"[A-Z]+", coord).group():
        result = result * 26 + ord(char) - 64
    return result


def _replace_master(master: Path, records: list[dict[str, object]]) -> None:
    if not master.is_file():
        raise SyncError(f"找不到格式模板：{master}")
    workbook = load_workbook(master, read_only=True)
    try:
        if workbook.sheetnames != [SHEET_NAME]:
            raise SyncError("本地总表工作表名称不符")
        headers = [cell.value for cell in workbook[SHEET_NAME][1]]
        if len(headers) != 37 or len(set(headers)) != 37 or "复核状态" not in headers:
            raise SyncError("本地总表的 37 列格式模板无效")
    finally:
        workbook.close()
    fd, temp = tempfile.mkstemp(prefix=".ocr_sync_", suffix=".xlsx", dir=master.parent)
    os.close(fd)
    try:
        with zipfile.ZipFile(master) as source, zipfile.ZipFile(temp, "w") as target:
            if SHEET_XML not in source.namelist():
                raise SyncError("模板缺少目标工作表 XML")
            for info in source.infolist():
                payload = source.read(info.filename)
                if info.filename == SHEET_XML:
                    payload = _build_sheet(payload, headers, records)
                target.writestr(info, payload)
        check = load_workbook(temp, read_only=True, data_only=True)
        try:
            sheet = check[SHEET_NAME]
            if sheet.max_row != len(records) + 1 or sheet.max_column != 37:
                raise SyncError("同步后行列数校验失败")
            for rowno, (cells, expected) in enumerate(zip(
                sheet.iter_rows(min_row=2, max_col=37, values_only=True), records, strict=True), 2):
                for colno, name in enumerate(headers, 1):
                    actual = cells[colno - 1]
                    value = None if name == "复核状态" else expected.get(name)
                    if value == "":
                        value = None
                    if isinstance(value, (datetime, date)) and isinstance(actual, (datetime, date)):
                        if isinstance(value, date) and not isinstance(value, datetime) and isinstance(actual, datetime):
                            actual = actual.date()
                        value = value.isoformat()
                        actual = actual.isoformat()
                    if actual != value:
                        raise SyncError(f"同步后单元格校验失败：{_letter(colno)}{rowno}")
        finally:
            check.close()
        try:
            os.replace(temp, master)
        except PermissionError as exc:
            raise SyncError("总表被 Excel 占用，请关闭后重试") from exc
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def last_sync_path(root: Path) -> Path:
    return root / "输出数据" / ".last-master-sync.json"


def last_sync(root: Path) -> str:
    try:
        return json.loads(last_sync_path(root).read_text(encoding="utf-8"))["at"]
    except (OSError, ValueError, KeyError):
        return "尚未同步"


def sync_master(root: Path) -> int:
    started = time.monotonic()
    try:
        return _sync_master(root, started)
    except (SyncError, OSError, ValueError, KeyError, ET.ParseError) as exc:
        _log("失败", started, f"；错误 {exc}", root)
        raise


def _sync_master(root: Path, started: float) -> int:
    url = _source_url()
    master = root / "输出数据" / MASTER_NAME
    if not master.is_file():
        raise SyncError(f"找不到格式模板：{master}")
    workbook = load_workbook(master, read_only=True)
    try:
        headers = [cell.value for cell in workbook[SHEET_NAME][1]]
        if len(headers) != 37 or len(set(headers)) != 37 or "复核状态" not in headers:
            raise SyncError("本地总表的 37 列格式模板无效")
        required = [name for name in headers if name != "复核状态"]
    finally:
        workbook.close()
    _log("开始导出", started, root=root)
    # CLI accepts only relative output directories under its working directory.
    with tempfile.TemporaryDirectory(prefix=".ocr_feishu_", dir=root) as temporary:
        directory = Path(temporary)
        old_cwd = Path.cwd()
        try:
            os.chdir(root)
            exported = _export(url, directory, time.monotonic() + TIMEOUT_SECONDS)
        finally:
            os.chdir(old_cwd)
        _log("导出完成，正在校验", started, root=root)
        records = _read_rows(exported, required)
        _replace_master(master, records)
    timestamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    try:
        last_sync_path(root).write_text(json.dumps({"at": timestamp, "records": len(records)}, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        _log("更新时间记录失败", started, f"；错误 {exc}", root)
    _log("已更新本地总表", started, f"；记录 {len(records)} 条", root)
    return len(records)
