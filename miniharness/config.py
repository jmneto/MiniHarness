"""Reading and writing the .env configuration file."""

from __future__ import annotations

import math
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

REQUIRED_KEYS = (
    "AZURE_TENANT_ID",
    "AZURE_CLIENT_ID",
    "AZURE_CLIENT_SECRET",
    "AZURE_OPENAI_ENDPOINT",
    "AZURE_OPENAI_DEPLOYMENT",
)
OPTIONAL_KEYS = (
    "REASONING_EFFORT",
    "APPROVE_COMMANDS",
    "DEFAULT_TIMEOUT_S",
    "TOOL_OUTPUT_MAX_CHARS",
    "REQUEST_TIMEOUT_S",
    "MAX_TURNS",
    "MAX_COST_USD",
    "PRICE_INPUT_PER_M",
    "PRICE_CACHED_INPUT_PER_M",
    "PRICE_OUTPUT_PER_M",
    "MINIHARNESS_HOME",
    "AUTHORITY_HOST",
)
KNOWN_KEYS = frozenset(REQUIRED_KEYS + OPTIONAL_KEYS)
DEFAULT_AUTHORITY_HOST = "https://login.microsoftonline.com"
MAX_TIMEOUT_S = 86400


class ConfigError(Exception):
    """A configuration problem; MiniHarness reports it and exits with code 2."""


@dataclass
class Config:
    env_path: Path
    tenant_id: str
    client_id: str
    client_secret: str = field(repr=False)
    endpoint: str
    deployment: str
    reasoning_effort: str
    approve_commands: bool
    default_timeout_s: int
    tool_output_max_chars: int
    request_timeout_s: int
    max_turns: int | None
    max_cost_usd: float | None
    price_input_per_m: float | None
    price_cached_input_per_m: float | None
    price_output_per_m: float | None
    home: Path
    authority_host: str

    @property
    def prices_configured(self) -> bool:
        return None not in (self.price_input_per_m, self.price_cached_input_per_m, self.price_output_per_m)

    def cost(self, input_tokens: int, cached_tokens: int, output_tokens: int) -> float | None:
        if not self.prices_configured:
            return None
        uncached = max(input_tokens - cached_tokens, 0)
        return (
            uncached * self.price_input_per_m
            + cached_tokens * self.price_cached_input_per_m
            + output_tokens * self.price_output_per_m
        ) / 1_000_000


def default_home() -> Path:
    profile = os.environ.get("USERPROFILE")
    return (Path(profile) if profile else Path.home()) / ".miniharness"


def parse_env_text(text: str) -> tuple[dict[str, tuple[str, int]], list[str]]:
    """Return {key: (value, line_number)} and warnings. Later duplicates win."""
    values: dict[str, tuple[str, int]] = {}
    warnings: list[str] = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if number == 1:
            line = line.lstrip("\ufeff")
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            warnings.append(f"line {number} is not KEY=VALUE and was ignored")
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key not in KNOWN_KEYS:
            warnings.append(f"unknown key {key} on line {number}")
        values[key] = (value, number)
    return values, warnings


def load_config(env_path: str | os.PathLike) -> tuple[Config, list[str]]:
    """Parse and validate .env. Raises ConfigError naming every bad key."""
    path = Path(env_path).resolve()
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{path} is not valid UTF-8 ({exc})") from None
    values, warnings = parse_env_text(text)
    errors: list[str] = []

    def where(key: str) -> str:
        line = values.get(key, ("", None))[1]
        return f"line {line}, {path}" if line else f"not set in {path}"

    def raw(key: str) -> str:
        return values.get(key, ("", None))[0]

    def required(key: str) -> str:
        value = raw(key)
        if not value:
            errors.append(f"{key} is required ({where(key)})")
        return value

    def boolean(key: str, default: bool) -> bool:
        value = raw(key)
        if not value:
            return default
        if value.lower() in ("true", "false"):
            return value.lower() == "true"
        errors.append(f"{key} must be true or false, not {value!r} ({where(key)})")
        return default

    def integer(key: str, default: int | None, low: int = 1, high: int | None = None) -> int | None:
        value = raw(key)
        if not value:
            return default
        if re.fullmatch(r"\+?\d+", value):
            number = int(value)
            if number >= low and (high is None or number <= high):
                return number
        limit = f"from {low} to {high}" if high else f"of at least {low}"
        errors.append(f"{key} must be a whole number {limit}, not {value!r} ({where(key)})")
        return default

    def number(key: str) -> float | None:
        value = raw(key)
        if not value:
            return None
        try:
            parsed = float(value)
        except ValueError:
            parsed = math.nan
        if math.isfinite(parsed) and parsed >= 0:
            return parsed
        errors.append(f"{key} must be a number of at least 0, not {value!r} ({where(key)})")
        return None

    tenant_id = required("AZURE_TENANT_ID")
    client_id = required("AZURE_CLIENT_ID")
    client_secret = required("AZURE_CLIENT_SECRET")
    endpoint = required("AZURE_OPENAI_ENDPOINT").rstrip("/")
    deployment = required("AZURE_OPENAI_DEPLOYMENT")
    if endpoint:
        if "YOUR-RESOURCE-NAME" in endpoint:
            errors.append(f"AZURE_OPENAI_ENDPOINT still contains the YOUR-RESOURCE-NAME placeholder ({where('AZURE_OPENAI_ENDPOINT')})")
        elif not re.match(r"https?://[^/]+", endpoint):
            errors.append(f"AZURE_OPENAI_ENDPOINT must be an http(s) URL ({where('AZURE_OPENAI_ENDPOINT')})")
        elif endpoint.lower().endswith("/responses"):
            errors.append(f"AZURE_OPENAI_ENDPOINT must not end with /responses ({where('AZURE_OPENAI_ENDPOINT')})")

    authority = (raw("AUTHORITY_HOST") or DEFAULT_AUTHORITY_HOST).rstrip("/")
    if not re.match(r"https?://[^/]+", authority):
        errors.append(f"AUTHORITY_HOST must be an http(s) URL ({where('AUTHORITY_HOST')})")

    home_value = raw("MINIHARNESS_HOME")
    if home_value:
        home = Path(home_value)
        if not home.is_absolute():
            home = path.parent / home
    else:
        home = default_home()

    config = Config(
        env_path=path,
        tenant_id=tenant_id,
        client_id=client_id,
        client_secret=client_secret,
        endpoint=endpoint,
        deployment=deployment,
        reasoning_effort=raw("REASONING_EFFORT") or "medium",
        approve_commands=boolean("APPROVE_COMMANDS", True),
        default_timeout_s=integer("DEFAULT_TIMEOUT_S", 120, 1, MAX_TIMEOUT_S),
        tool_output_max_chars=integer("TOOL_OUTPUT_MAX_CHARS", 30000, 100),
        request_timeout_s=integer("REQUEST_TIMEOUT_S", 900, 1),
        max_turns=integer("MAX_TURNS", None, 1),
        max_cost_usd=number("MAX_COST_USD"),
        price_input_per_m=number("PRICE_INPUT_PER_M"),
        price_cached_input_per_m=number("PRICE_CACHED_INPUT_PER_M"),
        price_output_per_m=number("PRICE_OUTPUT_PER_M"),
        home=home,
        authority_host=authority,
    )
    if errors:
        raise ConfigError("\n".join(errors))
    return config, warnings


def set_env_key(env_path: str | os.PathLike, key: str, value: str) -> None:
    """Change one key in .env, keeping every other byte; append the key if absent."""
    path = Path(env_path)
    text = path.read_bytes().decode("utf-8")
    lines = text.splitlines(keepends=True)
    newline = next((ln[len(ln.rstrip("\r\n")):] for ln in lines if ln.endswith(("\n", "\r"))), "\r\n" if os.name == "nt" else "\n")
    found = False
    for index, line in enumerate(lines):
        body = line.rstrip("\r\n")
        ending = line[len(body):]
        bom = "\ufeff" if index == 0 and body.startswith("\ufeff") else ""
        stripped = body.lstrip("\ufeff").strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        if stripped.split("=", 1)[0].strip() == key:
            lines[index] = f"{bom}{key}={value}{ending}"
            found = True
    if not found:
        if lines and not lines[-1].endswith(("\n", "\r")):
            lines[-1] += newline
        lines.append(f"{key}={value}{newline}")
    atomic_write_bytes(path, "".join(lines).encode("utf-8"))


def atomic_write_bytes(path: str | os.PathLike, data: bytes) -> None:
    """Write to a temporary file in the target's folder, then replace the target."""
    target = Path(path)
    fd, temp = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _replace(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def _replace(source: str, target: Path) -> None:
    # Another process (often the model's own pwsh command) may briefly hold the target open.
    for attempt in range(40):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == 39:
                raise
            time.sleep(0.05)
