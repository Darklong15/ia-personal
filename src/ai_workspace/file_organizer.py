"""Plan, apply, and undo local batches of file moves."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import tomllib
from typing import TextIO
import unicodedata
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ORGANIZE_CONFIG = ROOT / "config" / "organize.toml"
DEFAULT_MANIFESTS_DIR = ROOT / ".ai-workspace" / "organize" / "manifests"

_CATEGORIES = (
    "documents", "spreadsheets", "presentations", "images",
    "archives", "media", "code", "other",
)
_PROTECTED = {".git", ".venv", ".ai-workspace"}
_TEMP_SUFFIXES = {".crdownload", ".part", ".tmp"}
_TEMP_NAMES = {"desktop.ini", ".ds_store"}
_SYSTEM_DIRS = {
    "/etc", "/usr", "/system", "c:/windows", "c:/program files",
    "c:/program files (x86)",
}
_RESERVED_NAME = re.compile(r"(?i)(?:con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])$")
_BATCH_ID = re.compile(r"[a-zA-Z0-9_-]{1,100}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


class FileOrganizerError(ValueError):
    """An organizer operation could not proceed safely."""


@dataclass(frozen=True)
class OrganizationOperation:
    source: str
    destination: str
    sha256: str
    size_bytes: int
    action: str
    category: str


@dataclass(frozen=True)
class OrganizationPlan:
    source_dir: str
    target_root: str
    operations: tuple[OrganizationOperation, ...]

    def to_dict(self) -> dict:
        return {
            "source_dir": self.source_dir,
            "target_root": self.target_root,
            "operations": [asdict(operation) for operation in self.operations],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)

    def to_table(self) -> str:
        rows = [("Acción", "Categoría", "Bytes", "Origen", "Destino")]
        for operation in self.operations:
            rows.append((
                operation.action, operation.category, str(operation.size_bytes),
                ascii(Path(operation.source).name),
                ascii(str(Path(operation.destination).relative_to(self.target_root))),
            ))
        widths = [max(map(len, column)) for column in zip(*rows)]
        return "\n".join(
            " | ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip()
            for row in rows
        )


def _filesystem_errors(function):
    @wraps(function)
    def checked(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except (OSError, RuntimeError) as error:
            raise FileOrganizerError(str(error)) from error

    return checked


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _safe_path(path: str | Path, *, private: bool = False) -> Path:
    raw = Path(path)
    if ".." in raw.parts:
        raise FileOrganizerError(f"Ruta con salto '..': {str(raw)!r}")
    absolute = raw.absolute()
    protected = _PROTECTED - {".ai-workspace"} if private else _PROTECTED
    for segment in absolute.parts[1:]:
        if segment.casefold().rstrip(" .") in protected:
            raise FileOrganizerError(f"Ruta protegida: {str(absolute)!r}")
        if os.name == "nt" and (
            segment.endswith((" ", ".")) or ":" in segment
            or _RESERVED_NAME.fullmatch(segment.split(".")[0])
        ):
            raise FileOrganizerError(f"Componente de ruta inseguro: {segment!r}")
    spelling = absolute.as_posix().casefold()
    if (
        absolute == absolute.parent
        or any(spelling == root or spelling.startswith(root + "/") for root in _SYSTEM_DIRS)
    ):
        raise FileOrganizerError(f"Ruta crítica del sistema: {str(absolute)!r}")

    for component in (*reversed(absolute.parents), absolute):
        info = _lstat(component)
        if info is not None and _is_link(info):
            raise FileOrganizerError(f"Enlace o punto de reanálisis: {str(component)!r}")
    resolved = absolute.resolve()
    if resolved != absolute:
        raise FileOrganizerError(f"La ruta cambia al resolverse: {str(absolute)!r}")
    return resolved


def _directory(
    path: str | Path, *, private: bool = False, create: bool = False
) -> Path:
    checked = _safe_path(path, private=private)
    if create:
        checked.mkdir(parents=True, exist_ok=True)
        checked = _safe_path(checked, private=private)
    if not checked.is_dir():
        raise FileOrganizerError(f"Se requiere un directorio existente: {str(checked)!r}")
    return checked


def _destination(path: str | Path, root: Path) -> Path:
    checked = _safe_path(path)
    if checked == root or not checked.is_relative_to(root):
        raise FileOrganizerError(f"Destino fuera del directorio raíz: {str(checked)!r}")
    return checked


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _fingerprint(path: Path) -> tuple[str, int]:
    before = path.lstat()
    if _is_link(before) or not stat.S_ISREG(before.st_mode):
        raise FileOrganizerError(f"Se requiere un archivo regular: {str(path)!r}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if _identity(before) != _identity(opened):
            raise FileOrganizerError(f"El archivo cambió al abrirlo: {str(path)!r}")
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        after = os.fstat(stream.fileno())
    current = path.lstat()
    # On Windows fstat and lstat can report different change times for the same file.
    for first, last in ((opened, after), (before, current)):
        if (
            _identity(first) != _identity(last)
            or (first.st_size, first.st_mtime_ns, first.st_ctime_ns)
            != (last.st_size, last.st_mtime_ns, last.st_ctime_ns)
            or (first.st_mode != last.st_mode)
        ):
            raise FileOrganizerError(f"El archivo cambió al calcular su SHA-256: {str(path)!r}")
    return digest, opened.st_size


def _verify_file(path: Path, operation: OrganizationOperation) -> None:
    if _fingerprint(path) != (operation.sha256, operation.size_bytes):
        raise FileOrganizerError(f"El tamaño o SHA-256 cambió: {str(path)!r}")


def _safe_filename(name: str) -> str:
    def clean(value: str) -> str:
        ascii_value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore")
        return re.sub(r"[^a-z0-9]+", "_", ascii_value.decode().lower()).strip("_")

    original = Path(name)
    stem = clean(original.stem)[:180].rstrip("_") or "archivo"
    if _RESERVED_NAME.fullmatch(stem):
        stem = "archivo_" + stem
    suffix = clean(original.suffix)[:32].rstrip("_")
    return f"{stem}.{suffix}" if suffix else stem


def _load_config(path: Path) -> tuple[int, str, bool, dict, dict]:
    try:
        with _safe_path(path).open("rb") as stream:
            data = tomllib.load(stream)
    except (tomllib.TOMLDecodeError, UnicodeError) as error:
        raise FileOrganizerError(f"Configuración TOML inválida: {error}") from error
    maximum = data.get("max_files_per_batch")
    quarantine = data.get("quarantine_folder")
    normalize = data.get("normalize_filenames")
    rules = data.get("categories")
    if (
        data.get("version") != "1.0"
        or type(maximum) is not int or maximum < 1
        or not isinstance(quarantine, str)
        or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", quarantine)
        or _RESERVED_NAME.fullmatch(quarantine)
        or quarantine in _CATEGORIES
        or type(normalize) is not bool
        or not isinstance(rules, dict) or set(rules) - set(_CATEGORIES)
    ):
        raise FileOrganizerError("Configuración del organizador inválida")

    extensions = {}
    keywords = {}
    for category in _CATEGORIES:
        rule = rules.get(category, {})
        if not isinstance(rule, dict) or set(rule) - {"extensions", "keywords"}:
            raise FileOrganizerError(f"Regla inválida para {category}")
        for key, mapping in (("extensions", extensions), ("keywords", keywords)):
            terms = rule.get(key, [])
            if not isinstance(terms, list) or any(
                not isinstance(term, str) or not term.strip()
                or (key == "extensions" and not re.fullmatch(r"\.[a-zA-Z0-9]+", term))
                for term in terms
            ):
                raise FileOrganizerError(f"Regla inválida para {category}.{key}")
            for term in terms:
                mapping.setdefault(term.casefold(), category)
    return maximum, quarantine, normalize, extensions, keywords


def _destination_slot(
    directory: Path,
    name: str,
    root: Path,
    claimed: dict[Path, str],
    *,
    digest: str | None = None,
) -> tuple[Path, bool]:
    path = Path(name)
    index = 1
    while True:
        filename = name if index == 1 else f"{path.stem}_{index}{path.suffix}"
        candidate = _destination(directory / filename, root)
        info = _lstat(candidate)
        if candidate in claimed:
            if digest == claimed[candidate]:
                return candidate, True
        elif info is None:
            return candidate, False
        elif digest is not None and stat.S_ISREG(info.st_mode):
            if _fingerprint(candidate)[0] == digest:
                return candidate, True
        index += 1


@_filesystem_errors
def plan_organization(
    source_dir: str | Path,
    target_root: str | Path,
    config_path: str | Path = DEFAULT_ORGANIZE_CONFIG,
) -> OrganizationPlan:
    """Read direct files and propose a deterministic batch without writing."""
    source = _directory(source_dir)
    target = _directory(target_root)
    limit, quarantine, normalize, extensions, keywords = _load_config(Path(config_path))
    operations = []
    claimed: dict[Path, str] = {}
    for entry in sorted(source.iterdir(), key=lambda path: (path.name.casefold(), path.name)):
        if (
            entry.name.startswith(".") or entry.name.casefold() in _TEMP_NAMES
            or entry.suffix.casefold() in _TEMP_SUFFIXES
        ):
            continue
        info = entry.lstat()
        if _is_link(info):
            raise FileOrganizerError(f"Enlace en la carpeta de entrada: {str(entry)!r}")
        if not stat.S_ISREG(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_HIDDEN
        ):
            continue
        entry = _safe_path(entry)
        category = next(
            (group for word, group in keywords.items() if word in entry.name.casefold()),
            extensions.get(entry.suffix.casefold(), "other"),
        )
        name = _safe_filename(entry.name) if normalize else entry.name
        directory = _destination(target / category, target)
        if entry == directory / name or entry.parent == target / quarantine:
            continue
        digest, size = _fingerprint(entry)
        destination, duplicate = _destination_slot(
            directory, name, target, claimed, digest=digest,
        )
        action = "move"
        if duplicate:
            action = "quarantine"
            directory = _destination(target / quarantine, target)
            destination, _ = _destination_slot(directory, name, target, claimed)
        claimed[destination] = digest
        operations.append(
            OrganizationOperation(str(entry), str(destination), digest, size, action, category)
        )
        if len(operations) == limit:
            break
    return OrganizationPlan(str(source), str(target), tuple(operations))


def review_plan_interactively(
    plan: OrganizationPlan,
    input_fn: Callable[[str], str] = input,
    output_stream: TextIO | None = None,
) -> OrganizationPlan | None:
    """Return approved operations, or None when the entire review is cancelled."""
    output = sys.stdout if output_stream is None else output_stream

    def ask(prompt: str) -> str:
        print(prompt, file=output, flush=True)
        return input_fn("").strip().casefold()

    print(plan.to_table(), file=output)
    try:
        answer = ask("[A]probar todo, [R]evisar uno por uno, [C]ancelar")
        if answer == "a":
            return plan
        if answer != "r":
            return None
        approved = []
        for operation in plan.operations:
            print(
                f"{operation.source!r} -> {operation.destination!r} ({operation.action})",
                file=output,
            )
            answer = ask("[S]í / [O]mitir / [C]ancelar")
            if answer == "s":
                approved.append(operation)
            elif answer != "o":
                return None
        return replace(plan, operations=tuple(approved))
    except (EOFError, KeyboardInterrupt):
        return None


@contextmanager
def _manifest_lock(directory: Path) -> Iterator[None]:
    """Serialize manifest changes and release the lock when the process exits."""
    path = _safe_path(directory / ".lock", private=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags, 0o600), "r+b") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise FileOrganizerError("El candado de manifiestos debe ser un archivo regular")
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_manifest(path: Path, data: dict) -> None:
    path = _safe_path(path, private=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _operation_paths(
    operation: OrganizationOperation, source_dir: Path, target_root: Path
) -> tuple[Path, Path]:
    source = _safe_path(operation.source)
    destination = _destination(operation.destination, target_root)
    if (
        not Path(operation.source).is_absolute()
        or not Path(operation.destination).is_absolute()
        or source.parent != source_dir
        or destination.parent.parent != target_root
        or source == destination
        or operation.category not in _CATEGORIES
        or operation.action not in {"move", "quarantine"}
        or (operation.action == "move" and destination.parent.name != operation.category)
        or (operation.action == "quarantine" and destination.parent.name in _CATEGORIES)
        or not isinstance(operation.sha256, str) or not _DIGEST.fullmatch(operation.sha256)
        or type(operation.size_bytes) is not int or operation.size_bytes < 0
    ):
        raise FileOrganizerError("Operación fuera del alcance o con metadatos inválidos")
    return source, destination


def _move_file(source: Path, destination: Path, operation: OrganizationOperation) -> None:
    # POSIX rename can overwrite an existing file, so reserve the destination.
    # Windows rename already fails if the name exists. Reserve on Windows only
    # when shutil.move falls back to copying, to retain native metadata on rename.
    _safe_path(source)
    _safe_path(destination)
    _verify_file(source, operation)
    identity = None

    def reserve() -> tuple[int, int]:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(destination, flags, 0o600), "wb") as reserved:
            return _identity(os.fstat(reserved.fileno()))

    def check_reservation() -> None:
        info = destination.lstat()
        if _identity(info) != identity or _is_link(info):
            raise FileOrganizerError(f"El destino reservado cambió: {str(destination)!r}")

    def copy_into_reservation(original: str, reserved_path: str) -> None:
        nonlocal identity
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        if _safe_path(original) != source or _safe_path(reserved_path) != destination:
            raise FileOrganizerError("El movimiento cambió de origen o destino")
        if identity is None:
            identity = reserve()
        with os.fdopen(os.open(reserved_path, flags), "r+b") as output:
            if _identity(os.fstat(output.fileno())) != identity:
                raise FileOrganizerError("El destino reservado cambió antes de la copia")
            with Path(original).open("rb") as stream:
                shutil.copyfileobj(stream, output)
            output.flush()
            os.fsync(output.fileno())
        _verify_file(destination, operation)
        _verify_file(source, operation)
        shutil.copystat(source, destination, follow_symlinks=False)
        check_reservation()

    if os.name == "nt":
        if _lstat(destination) is not None:
            raise FileOrganizerError(f"El destino está ocupado: {str(destination)!r}")
    else:
        identity = reserve()
        check_reservation()
    try:
        shutil.move(source, destination, copy_function=copy_into_reservation)
    except (OSError, FileOrganizerError, KeyboardInterrupt):
        if identity is not None:
            try:
                _verify_file(source, operation)
                check_reservation()
                destination.unlink()
            except (OSError, FileOrganizerError):
                # Preserve both paths if the file or our reservation cannot be verified.
                pass
        raise


@_filesystem_errors
def apply_organization_plan(
    plan: OrganizationPlan, manifests_dir: str | Path = DEFAULT_MANIFESTS_DIR
) -> dict:
    """Execute approved moves with a durable intent record for each operation."""
    if not plan.operations:
        return {"batch_id": None, "status": "empty", "operations": []}
    source = _directory(plan.source_dir)
    target = _directory(plan.target_root)
    manifests = _directory(manifests_dir, private=True, create=True)
    if manifests == source:
        raise FileOrganizerError("La carpeta de manifiestos debe ser distinta del origen")
    with _manifest_lock(manifests):
        paths = [_operation_paths(op, source, target) for op in plan.operations]
        sources, destinations = map(set, zip(*paths))
        if len(sources) != len(paths) or len(destinations) != len(paths) or sources & destinations:
            raise FileOrganizerError("El plan contiene rutas repetidas o superpuestas")
        for operation, (original, destination) in zip(plan.operations, paths):
            _verify_file(original, operation)
            if _lstat(destination) is not None:
                raise FileOrganizerError(f"El destino está ocupado: {str(destination)!r}")
            parent_info = _lstat(destination.parent)
            if parent_info is not None and not stat.S_ISDIR(parent_info.st_mode):
                raise FileOrganizerError(f"El directorio de destino está ocupado: {destination.parent!s}")

        batch_id = uuid4().hex
        path = manifests / f"{batch_id}.json"
        data = {
            "schema_version": "1.0",
            "batch_id": batch_id,
            "created_at": _now(),
            "source_dir": str(source),
            "target_root": str(target),
            "status": "applying",
            "operations": [],
        }
        _write_manifest(path, data)
        for operation, (original, destination) in zip(plan.operations, paths):
            record = asdict(operation)
            data["pending_operation"] = record
            _write_manifest(path, data)
            try:
                _directory(destination.parent, create=True)
                _move_file(original, destination, operation)
            except (OSError, FileOrganizerError) as error:
                data["status"] = "apply_partial"
                _write_manifest(path, data)
                return {**data, "manifest": str(path), "error": str(error)}
            data["operations"].append(record)
            del data["pending_operation"]
            _write_manifest(path, data)
        data["status"] = "applied"
        _write_manifest(path, data)
        return {**data, "manifest": str(path)}


def _read_manifest(path: Path) -> dict:
    checked = _safe_path(path, private=True)
    info = checked.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise FileOrganizerError(f"Manifiesto inválido: {path.name!r}")
    try:
        data = json.loads(checked.read_text(encoding="utf-8"))
        if (
            not isinstance(data, dict)
            or data["schema_version"] != "1.0"
            or data["batch_id"] != path.stem
            or not _BATCH_ID.fullmatch(path.stem)
            or not isinstance(data["operations"], list)
            or not all(
                isinstance(data[field], str) and Path(data[field]).is_absolute()
                for field in ("source_dir", "target_root")
            )
            or datetime.fromisoformat(data["created_at"]).utcoffset() is None
        ):
            raise ValueError("esquema inválido")
    except (KeyError, TypeError, ValueError) as error:
        raise FileOrganizerError(f"Manifiesto inválido: {path.name!r}") from error
    return data


def _operation_from_record(record: dict) -> OrganizationOperation:
    fields = ("source", "destination", "sha256", "size_bytes", "action", "category")
    try:
        operation = OrganizationOperation(**{field: record[field] for field in fields})
        if not all(
            isinstance(value, str)
            for value in (operation.source, operation.destination, operation.category, operation.action)
        ):
            raise TypeError("tipos inválidos")
        return operation
    except (KeyError, TypeError) as error:
        raise FileOrganizerError("Operación inválida en el manifiesto") from error


@_filesystem_errors
def undo_organization_batch(
    manifests_dir: str | Path = DEFAULT_MANIFESTS_DIR, batch_id: str | None = None
) -> dict:
    """Restore a batch, recording conflicts so a later call can retry them."""
    manifests = _directory(manifests_dir, private=True)
    if batch_id is not None and (
        not _BATCH_ID.fullmatch(batch_id) or _RESERVED_NAME.fullmatch(batch_id)
    ):
        raise FileOrganizerError("Identificador de lote inválido")
    with _manifest_lock(manifests):
        if batch_id is None:
            active = []
            for path in sorted(manifests.glob("*.json")):
                data = _read_manifest(path)
                if not data.get("undone_at"):
                    active.append(data)
            if not active:
                raise FileOrganizerError("No hay lotes activos para revertir")
            data = max(
                active, key=lambda item: (
                    datetime.fromisoformat(item["created_at"]), item["batch_id"]
                )
            )
            path = manifests / f"{data['batch_id']}.json"
        else:
            path = manifests / f"{batch_id}.json"
            data = _read_manifest(path)

        result = {
            "batch_id": data["batch_id"], "manifest": str(path),
            "restored": [], "skipped": [],
        }
        if data.get("undone_at"):
            return {**result, "status": "already_undone", "undone_at": data["undone_at"]}

        source = _safe_path(data["source_dir"])
        target = _safe_path(data["target_root"])
        records = data["operations"]
        operations = [_operation_from_record(record) for record in records]
        pending = data.get("pending_operation")
        if pending is not None:
            operation = _operation_from_record(pending)
            try:
                original, destination = _operation_paths(operation, source, target)
                if _lstat(original) is None:
                    _verify_file(destination, operation)
                    records.append(pending)
                    operations.append(operation)
                else:
                    _verify_file(original, operation)
                    if _lstat(destination) is not None:
                        raise FileOrganizerError("Movimiento pendiente con ambos archivos presentes")
                del data["pending_operation"]
                _write_manifest(path, data)
            except (OSError, FileOrganizerError) as error:
                result["skipped"].append({**asdict(operation), "reason": str(error)})

        for operation, record in reversed(list(zip(operations, records))):
            if record.get("undone_at"):
                continue
            try:
                original, destination = _operation_paths(operation, source, target)
                if record.get("undo_pending") and _lstat(destination) is None:
                    # The prior process may have stopped between moving and journaling.
                    _verify_file(original, operation)
                else:
                    if not original.parent.is_dir():
                        raise FileOrganizerError("La carpeta de origen ya no existe")
                    if _lstat(original) is not None:
                        raise FileOrganizerError(f"El origen está ocupado: {str(original)!r}")
                    _verify_file(destination, operation)
                    record["undo_pending"] = True
                    _write_manifest(path, data)
                    _move_file(destination, original, operation)
            except (OSError, FileOrganizerError) as error:
                result["skipped"].append({**asdict(operation), "reason": str(error)})
                continue
            record.pop("undo_pending", None)
            record["undone_at"] = _now()
            _write_manifest(path, data)
            result["restored"].append(asdict(operation))

        if result["skipped"]:
            data["status"] = "undo_partial"
            data["skipped"] = result["skipped"]
        else:
            data["status"] = "undone"
            data["undone_at"] = _now()
            data.pop("skipped", None)
            result["undone_at"] = data["undone_at"]
        _write_manifest(path, data)
        return {**result, "status": data["status"]}
