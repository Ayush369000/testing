"""
Generates C# developer code using Claude per service:

  developer/
  ├── Program.cs                           ← DI composition root (Claude-generated)
  └── <service-slug>/
      ├── I<Service>Service.cs             ← interface contract  (Claude-generated)
      ├── <Service>Service.cs              ← implementation      (Claude-generated)
      ├── <Service>ServiceExtensions.cs    ← DI extension        (Claude-generated)
      └── Models/
          ├── <Service>Input.cs            ← input model         (Claude-generated)
          └── <Service>Output.cs           ← output model        (Claude-generated)
"""

from __future__ import annotations

from typing import Any

from pipeline._utils import slugify, pascal_case, GENERATED_BANNER
from pipeline.llm_client import generate


NAMESPACE = "IntegrationPlatform"

# ── System prompts ────────────────────────────────────────────────────────────

_CSHARP_SYSTEM = """\
You are a senior C# engineer specialising in integration platforms on Azure.
You write production-quality .NET 8 code following these non-negotiable rules:

Code quality
- Output ONLY valid C# code. No markdown fences, no explanation, no preamble.
- Use file-scoped namespaces.
- Use primary constructors where appropriate (.NET 8).
- Prefer records with init-only setters for models.
- All public members must have XML doc comments.
- Use nullable reference types (enable NRTs).
- Throw ArgumentNullException.ThrowIfNull() for all injected dependencies.
- Never swallow exceptions — log then rethrow or wrap in a domain exception.
- Use ILogger<T> structured logging with named placeholders, never string interpolation.
- Use cancellation tokens on every async method signature.

Azure / integration patterns
- Use Azure.Messaging.ServiceBus for all Service Bus operations.
- Use Microsoft.Data.SqlClient for SQL — never raw ADO, never EF unless asked.
- Use IHttpClientFactory for all outbound HTTP — never new HttpClient().
- Propagate correlation IDs through ILogger scope and outbound HTTP headers.
- Config values must be read from IConfiguration — never hardcoded.
"""

_INTERFACE_SYSTEM = _CSHARP_SYSTEM + """
You are generating an INTERFACE file only.
The interface must define exactly one method: ExecuteAsync.
Include XML doc on the interface and the method.
"""

_SERVICE_SYSTEM = _CSHARP_SYSTEM + """
You are generating a SERVICE IMPLEMENTATION file.
- Implement the interface fully — write real integration logic, not TODOs.
- Use the description, inputs, outputs, and config vars to infer what the
  service must actually do and implement it.
- Structure the method into private helper methods for readability.
- Handle OperationCanceledException explicitly (log warning, rethrow).
- Wrap all external calls (HTTP, SQL, Service Bus) in try/catch.
"""

_EXTENSIONS_SYSTEM = _CSHARP_SYSTEM + """
You are generating an IServiceCollection EXTENSION file only.
- Read every config var from IConfiguration with a null-guard.
- Register the service as Singleton.
- Register any IHttpClientFactory clients needed by the service.
- Return IServiceCollection for fluent chaining.
"""

_MODEL_SYSTEM = _CSHARP_SYSTEM + """
You are generating a MODEL (record) file only.
- Use a sealed record with init-only properties.
- Every property must have a sensible type (not just string for everything —
  use int, decimal, DateTimeOffset, bool, Guid, IReadOnlyList<T> as appropriate).
- Include XML doc on every property.
- Add [Required] and [JsonPropertyName] data annotations where appropriate.
"""

_PROGRAM_SYSTEM = _CSHARP_SYSTEM + """
You are generating a Program.cs entry point for an ASP.NET Core 8 application.
- Use WebApplication.CreateBuilder top-level statements.
- Call each Add<Service>Service extension in dependency order.
- Add health checks, structured logging (Serilog to Application Insights),
  and a /health endpoint.
- Use builder.Configuration which picks up environment variables automatically.
- Include comments explaining each registration section.
"""


# ── Public API ────────────────────────────────────────────────────────────────

def generate_developer(reqs: list[dict[str, Any]]) -> dict[str, str]:
    files: dict[str, str] = {}

    for req in reqs:
        slug = slugify(req["name"])
        cls = pascal_case(req["name"])

        files[f"{slug}/I{cls}Service.cs"] = _gen(
            _interface_prompt(req, cls),
            _INTERFACE_SYSTEM,
            f"{cls} — interface",
        )
        files[f"{slug}/{cls}Service.cs"] = _gen(
            _service_prompt(req, cls),
            _SERVICE_SYSTEM,
            f"{cls} — implementation",
        )
        files[f"{slug}/{cls}ServiceExtensions.cs"] = _gen(
            _extensions_prompt(req, cls),
            _EXTENSIONS_SYSTEM,
            f"{cls} — DI extensions",
        )
        files[f"{slug}/Models/{cls}Input.cs"] = _gen(
            _model_prompt(req, cls, kind="Input"),
            _MODEL_SYSTEM,
            f"{cls} — Input model",
        )
        files[f"{slug}/Models/{cls}Output.cs"] = _gen(
            _model_prompt(req, cls, kind="Output"),
            _MODEL_SYSTEM,
            f"{cls} — Output model",
        )

    files["Program.cs"] = _gen(
        _program_prompt(reqs),
        _PROGRAM_SYSTEM,
        "Program.cs",
    )

    return files


# ── Prompt builders ───────────────────────────────────────────────────────────

def _req_context(req: dict[str, Any]) -> str:
    inputs = "\n".join(f"  - {i}" for i in req.get("inputs", [])) or "  (none)"
    outputs = "\n".join(f"  - {o}" for o in req.get("outputs", [])) or "  (none)"
    config = "\n".join(
        f"  {k}: {v}" for k, v in req.get("config_vars", {}).items()
    ) or "  (none)"
    depends = ", ".join(req.get("depends_on", [])) or "none"

    return f"""\
Service      : {req['name']}
Namespace    : {NAMESPACE}.{pascal_case(req['name'])}
Source       : {req['source']}
Depends on   : {depends}

Description
───────────
{req.get('description', '')}

Inputs
──────
{inputs}

Outputs
───────
{outputs}

Config variables (read from IConfiguration)
────────────────────────────────────────────
{config}
"""


def _interface_prompt(req: dict[str, Any], cls: str) -> str:
    return f"""\
Generate the I{cls}Service interface.

{_req_context(req)}

File: {NAMESPACE}.{pascal_case(req['name'])}/I{cls}Service.cs

The interface must expose exactly one method:
  Task<{cls}Output> ExecuteAsync({cls}Input input, CancellationToken cancellationToken = default);

Use file-scoped namespace: {NAMESPACE}.{pascal_case(req['name'])}
Import: {NAMESPACE}.{pascal_case(req['name'])}.Models
"""


def _service_prompt(req: dict[str, Any], cls: str) -> str:
    return f"""\
Generate the {cls}Service implementation class.

{_req_context(req)}

File: {NAMESPACE}.{pascal_case(req['name'])}/{cls}Service.cs

Requirements
────────────
- sealed class, implements I{cls}Service
- Constructor injects: ILogger<{cls}Service>, IHttpClientFactory (if HTTP calls needed),
  and one string param per config var (read and validated by the DI extension).
- ExecuteAsync must implement the FULL integration logic described above.
  Do not write TODOs — write actual Azure SDK / HTTP / SQL code.
- Use Azure.Messaging.ServiceBus for any Service Bus publish/consume operations.
- Use IHttpClientFactory for any outbound HTTP calls.
- Propagate cancellationToken to every async call.
- Use ILogger structured logging with a correlation ID in scope.
- Use file-scoped namespace: {NAMESPACE}.{pascal_case(req['name'])}
"""


def _extensions_prompt(req: dict[str, Any], cls: str) -> str:
    config_keys = list(req.get("config_vars", {}).keys())
    return f"""\
Generate the {cls}ServiceExtensions static class.

{_req_context(req)}

File: {NAMESPACE}.{pascal_case(req['name'])}/{cls}ServiceExtensions.cs

Requirements
────────────
- Static class with one public method: Add{cls}Service(this IServiceCollection, IConfiguration)
- Read each config var from IConfiguration using configuration["KEY"]
  with a null-guard: ?? throw new InvalidOperationException("Missing config: KEY")
- Config keys to read: {", ".join(config_keys) or "(none)"}
- Register I{cls}Service as Singleton.
- If the service makes HTTP calls, register a named IHttpClientFactory client.
- Return IServiceCollection.
- Use file-scoped namespace: {NAMESPACE}.{pascal_case(req['name'])}
"""


def _model_prompt(req: dict[str, Any], cls: str, kind: str) -> str:
    items_key = "inputs" if kind == "Input" else "outputs"
    items = req.get(items_key, [])
    items_block = "\n".join(f"  - {i}" for i in items) or "  (none)"

    return f"""\
Generate the {cls}{kind} record model.

{_req_context(req)}

File: {NAMESPACE}.{pascal_case(req['name'])}.Models/{cls}{kind}.cs

{"Input" if kind == "Input" else "Output"} fields to model
{"─" * 40}
{items_block}

Requirements
────────────
- sealed record with init-only properties.
- Choose appropriate types (Guid, DateTimeOffset, decimal, int, bool,
  IReadOnlyList<T>) — do not use string for everything.
- Add [Required] on mandatory fields, [JsonPropertyName("camelCase")] on all.
- XML doc on every property.
- Use file-scoped namespace: {NAMESPACE}.{pascal_case(req['name'])}.Models
"""


def _program_prompt(reqs: list[dict[str, Any]]) -> str:
    services_block = "\n".join(
        f"  - {pascal_case(r['name'])}Service  "
        f"(namespace: {NAMESPACE}.{pascal_case(r['name'])}, "
        f"depends on: {', '.join(r.get('depends_on', [])) or 'none'})"
        for r in reqs
    )

    return f"""\
Generate Program.cs for an ASP.NET Core 8 integration platform host.

Namespace : {NAMESPACE}
Services to register (in dependency order)
──────────────────────────────────────────
{services_block}

Requirements
────────────
- Top-level statements, WebApplication.CreateBuilder.
- Add Serilog with Application Insights sink (read connection string from
  IConfiguration["APPINSIGHTS_CONNECTION_STRING"]).
- Call builder.Services.Add<Service>Service(builder.Configuration) for each service.
- Add health checks: builder.Services.AddHealthChecks()
- Map GET /health → HealthCheckResult
- Map GET /ready  → simple 200 OK
- Use file-scoped namespace: {NAMESPACE}
- Include using statements for all registered service namespaces.
"""


# ── Helper ────────────────────────────────────────────────────────────────────

def _gen(user_prompt: str, system_prompt: str, label: str) -> str:
    content = generate(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        label=label,
    )
    return f"{GENERATED_BANNER}\n\n{content}"