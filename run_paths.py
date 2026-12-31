"""Locate the CSV reports for each pipeline run."""

from datetime import datetime
from pathlib import Path
from tempfile import mkdtemp


WORKSPACE = Path(__file__).resolve().parent


def add_sources_argument(parser):
    parser.add_argument("--sources-dir", type=Path, metavar="DIR",
                        help="PDF 和归档索引的根目录，默认为项目下的 sources/")


def sources_path(workspace, sources_dir=None):
    path = workspace / "sources" if sources_dir is None else Path(sources_dir).expanduser().absolute()
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise ValueError(f"归档路径必须是目录，不能是文件或符号链接：{path}")
    return path


def new_run_dir(workspace):
    root = workspace / "runs"
    root.mkdir(parents=True, exist_ok=True)
    return Path(mkdtemp(prefix=datetime.now().strftime("%Y%m%d-%H%M%S-"), dir=root))


def csv_destination(workspace, output, *, sources_dir=None):
    path = Path(output)
    sources = sources_path(workspace, sources_dir)
    resolved = path.resolve()
    for archive in {workspace / "sources", sources}:
        if resolved.is_relative_to(archive.resolve()):
            raise ValueError(f"CSV 报告须保存在归档目录 {archive} 之外。")
    return path


def stage_output(workspace, filename, csv_path, output=None, *, sources_dir=None):
    if output is None:
        root = (workspace / "runs").resolve()
        parent = Path(csv_path).parent.resolve()
        if parent != root and parent.is_relative_to(root):
            run = root / parent.relative_to(root).parts[0]
        else:
            run = new_run_dir(workspace)
        output = run / filename
    return csv_destination(workspace, output, sources_dir=sources_dir)


def latest_stage_input(workspace, filename, *, sources_dir=None):
    candidates = (path for path in (workspace / "runs").glob(f"*/{filename}") if path.is_file())
    latest = max(candidates, key=lambda path: path.stat().st_mtime_ns, default=None)
    if latest is not None:
        return latest
    legacy = sources_path(workspace, sources_dir) / filename
    if legacy.is_file():
        return legacy
    raise FileNotFoundError(f"未找到 {filename}，请使用 --csv 指定输入清单。")
