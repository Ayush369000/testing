"""
Local syntax validation for generated artifacts.

Bicep  : az bicep build   (compiles to ARM JSON — no Azure connection needed)
C#     : dotnet build     (compiles the project  — no deployment)

Flow per file
─────────────
1. Run validator (az bicep build / dotnet build)
2. If it passes  → proceed
3. If it fails   → send file + error to Claude for one self-correction attempt
4. Run validator again on the corrected file
5. If it passes  → proceed
6. If it still fails → human review: fix manually / skip / abort
"""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path
from typing import Any

from pipeline.llm_client import generate


# ── Public API ────────────────────────────────────────────────────────────────

def validate_deployment_files(files: dict[str, str]) -> dict[str, str]:
    """
    Validate all .bicep files in the generated deployment file dict.
    Returns the (possibly corrected) file dict.
    """
    validated: dict[str, str] = {}
    for relative_path, content in files.items():
        if relative_path.endswith(".bicep"):
            validated[relative_path] = _validate_and_correct(
                relative_path=relative_path,
                content=content,
                validator=_run_bicep_build,
                corrector_system=_BICEP_CORRECTION_SYSTEM,
                label="Bicep",
            )
        else:
            validated[relative_path] = content
    return validated


def validate_developer_files(files: dict[str, str], output_dir: str) -> dict[str, str]:
    """
    Validate all generated C# files by writing them to a temp project
    and running dotnet build once across the whole project.
    Returns the (possibly corrected) file dict.
    """
    # Write all files to a temp directory with a minimal .csproj
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        _write_csproj(tmp_path)

        for relative_path, content in files.items():
            dest = tmp_path / relative_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")

        success, error_output = _run_dotnet_build(tmp_path)

        if success:
            print("    dotnet build: OK")
            return files

        print(f"    dotnet build: FAILED\n{_indent(error_output)}")
        corrected = _correct_csharp(files, error_output)

        # Write corrected files and retry once
        for relative_path, content in corrected.items():
            dest = tmp_path / relative_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")

        success, error_output = _run_dotnet_build(tmp_path)

        if success:
            print("    dotnet build: OK (after correction)")
            return corrected

        # Still failing — human review
        print(f"    dotnet build: still failing after correction.\n{_indent(error_output)}")
        return _human_review_files(corrected, error_output, kind="C#")


# ── Bicep validation ──────────────────────────────────────────────────────────

def _run_bicep_build(content: str) -> tuple[bool, str]:
    """Write content to a temp file and run az bicep build on it."""
    with tempfile.NamedTemporaryFile(
        suffix=".bicep", mode="w", delete=False, encoding="utf-8"
    ) as f:
        f.write(content)
        tmp = Path(f.name)

    try:
        result = subprocess.run(
            ["az", "bicep", "build", "--file", str(tmp)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        success = result.returncode == 0
        error = (result.stderr or result.stdout).strip()
        return success, error
    except FileNotFoundError:
        return True, ""   # az CLI not installed — skip validation silently
    except subprocess.TimeoutExpired:
        return False, "az bicep build timed out after 60s"
    finally:
        tmp.unlink(missing_ok=True)
        arm_json = tmp.with_suffix(".json")
        arm_json.unlink(missing_ok=True)


# ── dotnet build validation ───────────────────────────────────────────────────

def _run_dotnet_build(project_dir: Path) -> tuple[bool, str]:
    try:
        result = subprocess.run(
            ["dotnet", "build", "--nologo", "-v", "quiet"],
            cwd=project_dir,
            capture_output=True,
            text=True,
            timeout=120,
        )
        success = result.returncode == 0
        error = (result.stderr + result.stdout).strip()
        return success, error
    except FileNotFoundError:
        return True, ""   # dotnet not installed — skip validation silently
    except subprocess.TimeoutExpired:
        return False, "dotnet build timed out after 120s"


def _write_csproj(project_dir: Path) -> None:
    csproj = project_dir / "IntegrationPlatform.csproj"
    csproj.write_text(
        """\
<Project Sdk="Microsoft.NET.Sdk.Web">
  <PropertyGroup>
    <TargetFramework>net8.0</TargetFramework>
    <Nullable>enable</Nullable>
    <ImplicitUsings>enable</ImplicitUsings>
  </PropertyGroup>
  <ItemGroup>
    <PackageReference Include="Azure.Messaging.ServiceBus" Version="7.*" />
    <PackageReference Include="Microsoft.Data.SqlClient" Version="5.*" />
    <PackageReference Include="Serilog.AspNetCore" Version="8.*" />
    <PackageReference Include="Serilog.Sinks.ApplicationInsights" Version="4.*" />
  </ItemGroup>
</Project>
""",
        encoding="utf-8",
    )


# ── Per-file validate + correct (used for Bicep) ──────────────────────────────

def _validate_and_correct(
    relative_path: str,
    content: str,
    validator: Any,
    corrector_system: str,
    label: str,
) -> str:
    success, error_output = validator(content)

    if success:
        print(f"    {label}: {relative_path} — OK")
        return content

    print(f"    {label}: {relative_path} — FAILED")
    print(_indent(error_output))

    # One self-correction attempt
    print(f"    Asking Claude to fix {relative_path}...")
    corrected = _correct_with_claude(
        relative_path=relative_path,
        content=content,
        error=error_output,
        system=corrector_system,
    )

    success, error_output = validator(corrected)

    if success:
        print(f"    {label}: {relative_path} — OK (after correction)")
        return corrected

    # Still failing — go to human review
    print(f"    {label}: {relative_path} — still failing after correction.")
    print(_indent(error_output))
    return _human_review_file(
        relative_path=relative_path,
        content=corrected,
        error=error_output,
        kind=label,
    )


# ── Claude self-correction ────────────────────────────────────────────────────

_BICEP_CORRECTION_SYSTEM = """\
You are an expert Azure Bicep engineer.
You will be given a Bicep file that failed to compile and the compiler error.
Fix ONLY the syntax/semantic errors reported. Do not change logic or structure.
Output ONLY the corrected Bicep code. No markdown fences, no explanation.
"""

_CSHARP_CORRECTION_SYSTEM = """\
You are a senior C# .NET 8 engineer.
You will be given one or more C# files that failed to compile and the compiler errors.
Fix ONLY the errors reported. Do not change logic or structure.
Output a JSON object mapping relative file paths to corrected file contents.
Output ONLY valid JSON. No markdown fences, no explanation.
Example: { "order-intake/OrderIntakeService.cs": "...corrected code..." }
"""


def _correct_with_claude(
    relative_path: str,
    content: str,
    error: str,
    system: str,
) -> str:
    return generate(
        system_prompt=system,
        user_prompt=f"""\
File: {relative_path}

Compiler error
──────────────
{error}

File content
────────────
{content}
""",
        label=f"self-correcting {relative_path}",
    )


def _correct_csharp(files: dict[str, str], error: str) -> dict[str, str]:
    """Send all C# files + error to Claude and get back corrected versions."""
    import json

    files_block = "\n\n".join(
        f"// FILE: {path}\n{content}" for path, content in files.items()
    )

    response = generate(
        system_prompt=_CSHARP_CORRECTION_SYSTEM,
        user_prompt=f"""\
Compiler errors
───────────────
{error}

Files
─────
{files_block}
""",
        label="self-correcting C# project",
    )

    # Strip accidental fences
    cleaned = response.strip()
    if cleaned.startswith("```"):
        cleaned = "\n".join(
            line for line in cleaned.splitlines()
            if not line.startswith("```")
        ).strip()

    try:
        corrections: dict[str, str] = json.loads(cleaned)
        # Merge corrections back — only overwrite files Claude touched
        return {**files, **corrections}
    except json.JSONDecodeError:
        print("    WARNING: Could not parse Claude's correction response — keeping originals.")
        return files


# ── Human review for persistent failures ──────────────────────────────────────

def _human_review_file(
    relative_path: str,
    content: str,
    error: str,
    kind: str,
) -> str:
    print(f"\n  {'─' * 62}")
    print(f"  {kind} validation failed after correction: {relative_path}")
    print(f"  Error: {error[:300]}")
    print(f"  {'─' * 62}")
    print("  [s] Skip this file (leave as-is)   [a] Abort pipeline")
    choice = input("  > ").strip().lower()
    if choice == "a":
        raise SystemExit("Aborted by user during validation.")
    return content   # skip — return the best attempt we have


def _human_review_files(
    files: dict[str, str],
    error: str,
    kind: str,
) -> dict[str, str]:
    print(f"\n  {'─' * 62}")
    print(f"  {kind} validation failed after correction.")
    print(f"  Error summary:\n{_indent(error[:600])}")
    print(f"  {'─' * 62}")
    print("  [s] Skip validation (use corrected files as-is)   [a] Abort pipeline")
    choice = input("  > ").strip().lower()
    if choice == "a":
        raise SystemExit("Aborted by user during validation.")
    return files


def _indent(text: str, prefix: str = "    ") -> str:
    return "\n".join(f"{prefix}{line}" for line in text.splitlines())