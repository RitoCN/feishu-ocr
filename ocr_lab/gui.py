"""Simple desktop interface for running the existing OCR workflow."""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
import tkinter as tk

from .master import MASTER_NAME
from .model import DEFAULT_MODEL
from .cli import INPUT_TYPES


class OCRWindow:
    def __init__(self, root: tk.Tk, project_root: Path) -> None:
        self.root = root
        self.project_root = project_root.resolve()
        self.inbox = self.project_root / "待识别图片"
        self.output = self.project_root / "输出数据"
        self.master_path = self.output / MASTER_NAME
        self.log_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self.running = False
        self.api_key = tk.StringVar()
        self.status = tk.StringVar(value="准备就绪")

        self.inbox.mkdir(exist_ok=True)
        self._build()
        self.api_key.trace_add("write", lambda *_: self._sync_run_button())
        self.refresh_files()
        self.root.after(120, self._drain_log_queue)
        self.root.protocol("WM_DELETE_WINDOW", self._close)

    def _build(self) -> None:
        self.root.title("实验室 OCR 结果回填")
        self.root.geometry("1080x780")
        self.root.minsize(940, 680)
        self.root.configure(bg="#f3f6fa")

        style = ttk.Style(self.root)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("TFrame", background="#f3f6fa")
        style.configure("Card.TFrame", background="#ffffff")
        style.configure("TLabel", background="#f3f6fa", foreground="#202b3c", font=("Microsoft YaHei UI", 10))
        style.configure("Card.TLabel", background="#ffffff", foreground="#202b3c", font=("Microsoft YaHei UI", 10))
        style.configure("Title.TLabel", background="#f3f6fa", foreground="#172b4d", font=("Microsoft YaHei UI", 22, "bold"))
        style.configure("Sub.TLabel", background="#f3f6fa", foreground="#61718a", font=("Microsoft YaHei UI", 10))
        style.configure("Section.TLabel", background="#ffffff", foreground="#172b4d", font=("Microsoft YaHei UI", 12, "bold"))
        style.configure("Hint.TLabel", background="#ffffff", foreground="#66758b", font=("Microsoft YaHei UI", 9))
        style.configure("Primary.TButton", font=("Microsoft YaHei UI", 11, "bold"), padding=(12, 10))
        style.configure("Treeview", rowheight=30, font=("Microsoft YaHei UI", 10))
        style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 9, "bold"))

        page = ttk.Frame(self.root, padding=(24, 20, 24, 18))
        page.pack(fill="both", expand=True)

        header = ttk.Frame(page)
        header.pack(fill="x", pady=(0, 16))
        ttk.Label(header, text="实验室 OCR 结果回填", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            header,
            text="选择扫描图片或 PDF，识别后按单号和样品序号回填到现有总表。",
            style="Sub.TLabel",
        ).pack(anchor="w", pady=(4, 0))

        body = ttk.Panedwindow(page, orient="horizontal")
        body.pack(fill="both", expand=True)
        left = ttk.Frame(body, style="Card.TFrame", padding=16)
        right = ttk.Frame(body, style="Card.TFrame", padding=16)
        body.add(left, weight=7)
        body.add(right, weight=4)

        file_header = ttk.Frame(left, style="Card.TFrame")
        file_header.pack(fill="x")
        ttk.Label(file_header, text="待处理文件", style="Section.TLabel").pack(side="left")
        self.file_count = tk.StringVar(value="0 个文件")
        ttk.Label(file_header, textvariable=self.file_count, style="Hint.TLabel").pack(side="right")
        ttk.Label(
            left,
            text="支持 JPG、JPEG、PNG 和多页 PDF。成功处理的文件会自动归档。",
            style="Hint.TLabel",
        ).pack(anchor="w", pady=(6, 12))

        tree_frame = ttk.Frame(left, style="Card.TFrame")
        tree_frame.pack(fill="both", expand=True)
        self.file_tree = ttk.Treeview(tree_frame, columns=("kind", "size"), show="tree headings", selectmode="extended")
        self.file_tree.heading("#0", text="文件名称", anchor="w")
        self.file_tree.heading("kind", text="类型", anchor="center")
        self.file_tree.heading("size", text="大小", anchor="e")
        self.file_tree.column("#0", width=330, minwidth=180, stretch=True)
        self.file_tree.column("kind", width=76, minwidth=68, anchor="center", stretch=False)
        self.file_tree.column("size", width=86, minwidth=76, anchor="e", stretch=False)
        scroll = ttk.Scrollbar(tree_frame, orient="vertical", command=self.file_tree.yview)
        self.file_tree.configure(yscrollcommand=scroll.set)
        self.file_tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        file_actions = ttk.Frame(left, style="Card.TFrame")
        file_actions.pack(fill="x", pady=(12, 0))
        self.add_button = ttk.Button(file_actions, text="添加图片 / PDF", command=self.add_files)
        self.add_button.pack(side="left")
        ttk.Button(file_actions, text="打开所选文件", command=self.open_selected).pack(side="left", padx=(8, 0))
        ttk.Button(file_actions, text="打开待处理文件夹", command=lambda: self.open_path(self.inbox)).pack(side="right")

        ttk.Label(right, text="识别设置", style="Section.TLabel").pack(anchor="w")
        ttk.Label(
            right,
            text="将扫描件发送到已配置的 OCR 模型接口进行识别。",
            style="Hint.TLabel",
            wraplength=290,
            justify="left",
        ).pack(anchor="w", pady=(6, 12))

        ttk.Label(right, text="API Key", style="Card.TLabel").pack(anchor="w")
        key_row = ttk.Frame(right, style="Card.TFrame")
        key_row.pack(fill="x", pady=(5, 4))
        self.key_entry = ttk.Entry(key_row, textvariable=self.api_key, show="●")
        self.key_entry.pack(side="left", fill="x", expand=True)
        self.reveal_button = ttk.Button(key_row, text="显示", width=6, command=self.toggle_key)
        self.reveal_button.pack(side="left", padx=(6, 0))
        if os.environ.get("DASHSCOPE_API_KEY", "").strip():
            key_help = "已检测到系统中配置的 Key；也可以在此输入临时 Key。"
        else:
            key_help = "请粘贴 OCR 服务 API Key。Key 只用于本次运行，不会保存到文件。"
        ttk.Label(right, text=key_help, style="Hint.TLabel", wraplength=290, justify="left").pack(anchor="w", pady=(0, 14))

        ttk.Separator(right).pack(fill="x", pady=(0, 13))
        ttk.Label(right, text="写入范围", style="Section.TLabel").pack(anchor="w")
        ttk.Label(
            right,
            text="只更新总表中已有样品对应的“细菌总数”“真菌总数”和“复核状态”。无法可靠识别或无法匹配的结果会保留原值，并记录到异常清单。",
            style="Hint.TLabel",
            wraplength=290,
            justify="left",
        ).pack(anchor="w", pady=(6, 12))

        self.run_button = ttk.Button(
            right,
            text="开始识别并更新总表",
            style="Primary.TButton",
            command=self.start_processing,
        )
        self.run_button.pack(fill="x", pady=(0, 8))
        ttk.Label(right, textvariable=self.status, style="Hint.TLabel", wraplength=290).pack(anchor="w")

        ttk.Separator(right).pack(fill="x", pady=(14, 12))
        ttk.Label(right, text="结果与记录", style="Section.TLabel").pack(anchor="w")
        ttk.Button(right, text="打开输出文件夹", command=lambda: self.open_path(self.output)).pack(fill="x", pady=(9, 5))
        ttk.Button(right, text="查看本次核对清单", command=lambda: self.open_path(self.output / "本次OCR核对清单.csv")).pack(fill="x", pady=5)
        ttk.Button(right, text="查看本次异常清单", command=lambda: self.open_path(self.output / "本次OCR异常清单.csv")).pack(fill="x", pady=5)
        ttk.Label(
            right,
            text=f"当前模型：{os.environ.get('DASHSCOPE_MODEL', DEFAULT_MODEL)}\n业务总表：{MASTER_NAME}",
            style="Hint.TLabel",
            wraplength=290,
            justify="left",
        ).pack(anchor="w", pady=(10, 0))

        log_card = ttk.Frame(page, style="Card.TFrame", padding=12)
        log_card.pack(fill="both", expand=False, pady=(14, 0))
        log_heading = ttk.Frame(log_card, style="Card.TFrame")
        log_heading.pack(fill="x", pady=(0, 7))
        ttk.Label(log_heading, text="处理记录", style="Section.TLabel").pack(side="left")
        ttk.Label(log_heading, text="可在此查看识别进度和需要处理的问题", style="Hint.TLabel").pack(side="right")
        log_frame = ttk.Frame(log_card, style="Card.TFrame")
        log_frame.pack(fill="both", expand=True)
        self.log = tk.Text(
            log_frame,
            height=7,
            wrap="word",
            font=("Consolas", 9),
            bg="#f8fafc",
            fg="#29374a",
            relief="flat",
            padx=9,
            pady=8,
            state="disabled",
        )
        log_scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=log_scroll.set)
        self.log.pack(side="left", fill="both", expand=True)
        log_scroll.pack(side="right", fill="y")

        self._append_log(f"项目目录：{self.project_root}")
        self._append_log(f"总表状态：{'已找到' if self.master_path.is_file() else '未找到'}")

    def refresh_files(self) -> None:
        for item in self.file_tree.get_children():
            self.file_tree.delete(item)
        files = sorted(
            (path for path in self.inbox.iterdir() if path.is_file() and path.suffix.lower() in INPUT_TYPES),
            key=lambda path: path.name.casefold(),
        )
        for path in files:
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            size_label = f"{size / (1024 * 1024):.1f} MB" if size >= 1024 * 1024 else f"{max(1, size // 1024)} KB"
            self.file_tree.insert("", "end", iid=str(path), text=path.name,
                                  values=(path.suffix[1:].upper(), size_label))
        self.file_count.set(f"{len(files)} 个文件")
        self._sync_run_button()

    def _sync_run_button(self) -> None:
        files = self.file_tree.get_children()
        key_available = bool(self.api_key.get().strip() or os.environ.get("DASHSCOPE_API_KEY", "").strip())
        ready = bool(files and key_available and self.master_path.is_file() and not self.running)
        self.run_button.configure(state="normal" if ready else "disabled")
        self.add_button.configure(state="disabled" if self.running else "normal")
        if self.running:
            self.status.set("正在识别，请稍候…")
        elif files and not self.master_path.is_file():
            self.status.set(f"找不到业务总表：{self.master_path}")
        elif files and not key_available:
            self.status.set("请先填写 OCR 服务 API Key。")
        elif files:
            self.status.set("文件已就绪，可以开始识别。")
        else:
            self.status.set("请添加要识别的图片或 PDF。")

    def add_files(self) -> None:
        chosen = filedialog.askopenfilenames(
            parent=self.root,
            title="选择扫描图片或 PDF",
            initialdir=str(self.project_root),
            filetypes=[("图片或 PDF", "*.jpg *.jpeg *.png *.pdf"), ("所有文件", "*.*")],
        )
        if not chosen:
            return
        added = 0
        errors: list[str] = []
        for source_name in chosen:
            source = Path(source_name)
            if source.suffix.lower() not in INPUT_TYPES or not source.is_file():
                errors.append(f"不支持的文件：{source.name}")
                continue
            try:
                if source.resolve().parent == self.inbox.resolve():
                    continue
                target = self.inbox / source.name
                counter = 2
                while target.exists():
                    target = self.inbox / f"{source.stem} ({counter}){source.suffix.lower()}"
                    counter += 1
                shutil.copy2(source, target)
                added += 1
            except OSError as exc:
                errors.append(f"{source.name}：{exc}")
        self.refresh_files()
        if added:
            self._append_log(f"已添加 {added} 个文件到待处理列表。")
        if errors:
            messagebox.showwarning("部分文件未添加", "\n".join(errors[:8]), parent=self.root)

    def open_selected(self) -> None:
        selected = self.file_tree.selection()
        if not selected:
            messagebox.showinfo("打开文件", "请先从列表中选择一个文件。", parent=self.root)
            return
        for item in selected:
            self.open_path(Path(item))

    def open_path(self, path: Path) -> None:
        if not path.exists():
            messagebox.showinfo("文件尚未生成", f"找不到此文件：\n{path}", parent=self.root)
            return
        try:
            if os.name == "nt":
                os.startfile(str(path))  # type: ignore[attr-defined]
            elif path.is_dir():
                subprocess.Popen(["xdg-open", str(path)])
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except OSError as exc:
            messagebox.showerror("无法打开", f"{path}\n\n{exc}", parent=self.root)

    def toggle_key(self) -> None:
        showing = self.key_entry.cget("show") == ""
        self.key_entry.configure(show="●" if showing else "")
        self.reveal_button.configure(text="显示" if showing else "隐藏")

    def start_processing(self) -> None:
        files = list(self.file_tree.get_children())
        if self.running or not files:
            return
        if not self.master_path.is_file():
            messagebox.showerror("找不到业务总表", f"请确认总表存在：\n{self.master_path}", parent=self.root)
            return
        key = self.api_key.get().strip()
        if not key and not os.environ.get("DASHSCOPE_API_KEY", "").strip():
            messagebox.showerror("需要 API Key", "请先填写 OCR 服务 API Key。", parent=self.root)
            return

        details = (
            f"本次将处理待处理列表中的 {len(files)} 个文件。\n\n"
            "图片和 PDF 页面会发送到配置的 OCR 模型接口进行识别。成功后，程序会按单号和样品序号匹配现有总表，"
            "只更新细菌总数、真菌总数和复核状态。无法确认或无法匹配的项目会保留原值并记入异常清单。\n\n"
            "建议先关闭 Excel 中已打开的总表，并保留一份备份副本。\n\n"
            "是否继续？"
        )
        if not messagebox.askyesno("确认开始识别", details, icon="question", parent=self.root):
            return

        environment = os.environ.copy()
        environment["PYTHONUTF8"] = "1"
        environment["PYTHONIOENCODING"] = "utf-8"
        if key:
            environment["DASHSCOPE_API_KEY"] = key
        command = [sys.executable, "-u", str(self.project_root / "run.py"),
                   "--root", str(self.project_root), "run"]
        self.running = True
        self._sync_run_button()
        self._append_log("开始处理…")
        self._append_log(f"待处理文件：{len(files)} 个；模型：{environment.get('DASHSCOPE_MODEL', DEFAULT_MODEL)}")
        threading.Thread(target=self._run_process, args=(command, environment), daemon=True).start()

    def _run_process(self, command: list[str], environment: dict[str, str]) -> None:
        try:
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            process = subprocess.Popen(
                command,
                cwd=self.project_root,
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creation_flags,
            )
            assert process.stdout is not None
            for line in process.stdout:
                self.log_queue.put(("line", line.rstrip("\r\n")))
            code = process.wait()
            self.log_queue.put(("done", code))
        except Exception as exc:
            self.log_queue.put(("launch_error", str(exc)))

    def _drain_log_queue(self) -> None:
        try:
            while True:
                kind, value = self.log_queue.get_nowait()
                if kind == "line":
                    self._append_log(str(value))
                elif kind == "done":
                    self.running = False
                    self.refresh_files()
                    if value == 0:
                        self.status.set("处理完成。请查看核对清单，并复核标记为异常的项目。")
                        self._append_log("处理完成。")
                    else:
                        self.status.set("处理结束，存在失败项。请查看处理记录和异常清单。")
                        self._append_log(f"处理结束，程序返回代码：{value}")
                elif kind == "launch_error":
                    self.running = False
                    self.refresh_files()
                    self.status.set("无法启动识别程序。")
                    self._append_log(f"启动失败：{value}")
                    messagebox.showerror("无法启动识别程序", str(value), parent=self.root)
        except queue.Empty:
            pass
        self.root.after(120, self._drain_log_queue)

    def _append_log(self, message: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", message + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _close(self) -> None:
        if self.running:
            messagebox.showinfo("正在识别", "请等待当前识别完成后再关闭窗口。", parent=self.root)
            return
        self.root.destroy()


def launch(project_root: Path) -> int:
    root = tk.Tk()
    OCRWindow(root, project_root)
    root.mainloop()
    return 0
