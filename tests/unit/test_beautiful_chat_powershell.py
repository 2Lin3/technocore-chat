"""Static safety and protocol coverage checks for the native Windows demo."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "examples" / "beautiful_chat.ps1"
TEXT = SCRIPT.read_text(encoding="ascii")


def test_script_is_ascii_so_windows_powershell_51_reads_it_reliably() -> None:
    raw = SCRIPT.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    decoded = raw.decode("ascii")
    assert decoded.replace("\r\n", "\n") == TEXT
    assert "\r" not in decoded.replace("\r\n", "")
    assert "#requires -Version 5.1" in TEXT


def test_available_powershell_parsers_accept_the_script() -> None:
    interpreters: list[str] = []
    seen: set[str] = set()
    for name in ("powershell.exe", "pwsh"):
        resolved = shutil.which(name)
        if resolved is not None and resolved.casefold() not in seen:
            interpreters.append(resolved)
            seen.add(resolved.casefold())
    if not interpreters:
        pytest.skip("neither Windows PowerShell nor PowerShell is installed")

    environment = os.environ.copy()
    environment["TECHNOCORE_DEMO_PARSE_FILE"] = str(SCRIPT)
    command = (
        "$tokens=$null; $errors=$null; "
        "[System.Management.Automation.Language.Parser]::ParseFile("
        "$env:TECHNOCORE_DEMO_PARSE_FILE,[ref]$tokens,[ref]$errors) | Out-Null; "
        "if ($errors.Count -ne 0) { "
        "$errors | ForEach-Object { [Console]::Error.WriteLine($_.ToString()) }; exit 1 }"
    )
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for interpreter in interpreters:
        parsed = subprocess.run(
            [interpreter, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            check=False,
            creationflags=creation_flags,
            env=environment,
            text=True,
        )
        assert parsed.returncode == 0, (
            f"{interpreter} rejected {SCRIPT}:\n{parsed.stdout}\n{parsed.stderr}"
        )


def test_every_demo_api_request_is_confined_to_the_selected_loopback_port() -> None:
    lower = TEXT.lower()
    assert "technocore.chat" not in lower
    assert "https://" not in lower
    assert '"http://127.0.0.1:$($script:port)"' in lower
    assert "--host 127.0.0.1" in lower
    assert "$handler.useproxy = $false" in lower
    assert "$handler.allowautoredirect = $false" in lower
    assert "function assert-loopbackuri" in lower
    assert "$uri.host -eq '127.0.0.1'" in lower
    assert "$uri.port -eq $script:port" in lower
    assert "$script:http.getasync($uri)" in lower


def test_server_and_cleanup_processes_cannot_create_console_windows() -> None:
    lower = TEXT.lower()
    stop = lower.split("function stop-servertree {", 1)[1].split(
        "function remove-demodirectory", 1
    )[0]
    final_cleanup = lower.rsplit("\nfinally {", 1)[1]
    assert "start-process" not in lower
    assert "-nonewwindow" not in lower
    assert "$info.useshellexecute = $false" in lower
    assert "$info.createnowindow = $true" in lower
    assert "processwindowstyle]::hidden" in lower
    assert "function start-hiddenprocess" in lower
    assert "taskkill.exe" in lower
    assert '"/pid $($script:server.id) /t /f"' in lower
    assert "$killer.exitcode -ne 0" in lower
    assert "-not $script:server.waitforexit(5000)" in lower
    assert "server tree cleanup failed" in lower
    assert "$stopfailed = $true" in lower
    assert "if (-not $stopfailed)" in lower
    assert "preserving demo data" in lower
    assert stop.index("$killer.exitcode -ne 0") < stop.index(
        "-not $script:server.waitforexit(5000)"
    )
    assert stop.index("$script:server.kill()") < stop.index("server tree cleanup failed")
    assert (
        final_cleanup.index("if (-not $stopfailed)")
        < final_cleanup.index("remove-demodirectory")
        < final_cleanup.index("preserving demo data")
    )
    assert final_cleanup.index("set-location -literalpath") < final_cleanup.index(
        "if ($cleanuperrors.count -gt 0)"
    )


def test_server_environment_clears_inherited_knobs_before_setting_demo_values() -> None:
    lower = TEXT.lower()
    remove = "$serverinfo.environmentvariables.remove($environmentname)"
    first_assignment = "$serverinfo.environmentvariables['chat_root']"
    process_start = "$script:server.start()"
    assert "$serverinfo.environmentvariables.keys" in lower
    assert "$environmentname.startswith(" in lower
    assert "'chat_'," in lower
    assert "$environmentname.equals(" in lower
    assert "'web_concurrency'," in lower
    assert "[stringcomparison]::ordinalignorecase" in lower
    assert remove in lower
    assert lower.index(remove) < lower.index(first_assignment)
    assert "$serverinfo.environmentvariables['web_concurrency'] = '1'" in lower
    assert lower.index(first_assignment) < lower.index(process_start)


def test_state_is_child_scoped_temporary_and_recursively_removed_only_after_validation() -> None:
    lower = TEXT.lower()
    assert "[io.path]::gettemppath()" in lower
    assert "'technocore-beautiful-' + [guid]::newguid().tostring('n')" in lower
    assert "$serverinfo.environmentvariables['chat_root'] = $script:chatroot" in lower
    assert "$serverinfo.environmentvariables['chat_rate_write'] = '30'" in lower
    assert "$serverinfo.environmentvariables['chat_rate_read'] = '120'" in lower
    assert "finally {" in lower
    assert "^technocore-beautiful-[0-9a-f]{32}$" in lower
    assert "$targetparent.equals(" in lower
    assert "$expectedparent," in lower
    assert "[stringcomparison]::ordinalignorecase" in lower
    assert "remove-item -literalpath $target -recurse -force" in lower


def test_demo_covers_the_shell_examples_core_protocol_stages() -> None:
    required = (
        "read    get /r/<room>",
        "/say/alice/",
        "?since=1",
        "/kv/topic/",
        "?if_absent=1",
        "?if=the%20wrong",
        "/say-signed/",
        "/kv/room-owners/",
        "d-demo-intro",
        "p-demointro3f9c2a",
        "# budget:",
        "scripts/sign.py",
    )
    lower = TEXT.lower()
    for marker in required:
        assert marker in lower, marker

    assert ("0102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f20") in lower
    assert "[char]0x200b" in lower
    assert "run --quiet scripts/sign.py" in lower
    assert "run --frozen scripts/sign.py" not in lower
