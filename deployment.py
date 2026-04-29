"""
Generates deployment artifacts using Claude:

  deployment/
  ├── main.bicep                   ← root orchestrator (Claude-generated)
  ├── azure-pipelines.yaml         ← CI/CD pipeline  (Claude-generated)
  └── <service-slug>/
      └── module.bicep             ← per-service Bicep module (Claude-generated)

Config variables are written as {{PLACEHOLDER}} tokens.
The renderer resolves these against the chosen .env file at write time.
"""

from __future__ import annotations

from typing import Any

from pipeline._utils import slugify, GENERATED_BANNER
from pipeline.llm_client import generate


# ── System prompts ────────────────────────────────────────────────────────────

_BICEP_MODULE_SYSTEM = """\
You are an expert Azure Bicep engineer specialising in integration platform infrastructure.

Rules you must follow without exception:
- Output ONLY valid Bicep code. No markdown fences, no explanation, no preamble.
- Every config variable must be declared as a @description-annotated param.
- All config variable values must use the {{PLACEHOLDER}} token format so they
  can be resolved by an external renderer at deploy time.
  Example:  param serviceBusNamespace string = '{{SERVICE_BUS_NAMESPACE}}'
- Use targetScope = 'resourceGroup' unless explicitly told otherwise.
- Use the latest stable API versions for all resources.
- Always include a tags block on every resource with at minimum:
    environment: environment
    managedBy: 'integration-pipeline'
- Include a descriptive comment block at the top of the file.
- Emit outputs for every resource name and ID that a downstream module might need.
- Never hard-code subscription IDs, resource group names, or connection strings.
"""

_BICEP_ROOT_SYSTEM = """\
You are an expert Azure Bicep engineer specialising in integration platform infrastructure.

Rules you must follow without exception:
- Output ONLY valid Bicep code. No markdown fences, no explanation, no preamble.
- This is the ROOT orchestrator. It must import every service module using
  the module keyword and pass shared params to each.
- Shared params (environment, location, plus any config vars used by more than
  one module) must be declared at the top with @description annotations.
- All config variable default values must use {{PLACEHOLDER}} token format.
- Wire outputs from upstream modules as inputs to downstream modules where
  the dependency graph requires it.
- targetScope = 'resourceGroup'.
- Include aggregated outputs at the bottom.
"""

_PIPELINE_SYSTEM = """\
You are an expert Azure DevOps engineer specialising in integration platform CI/CD.

Rules you must follow without exception:
- Output ONLY a valid azure-pipelines.yaml. No markdown fences, no explanation.
- Use deployment: jobs (not plain job:) for every stage — this gives environment
  approvals and deployment history in Azure DevOps.
- Every stage must run a Bicep what-if step BEFORE the actual deployment step.
- Use --mode Incremental for all az deployment group create calls.
- Honour the dependsOn relationships provided in the service list.
- Variable values must use the $(VAR_NAME) syntax referencing pipeline variables.
- Pipeline variables must include all config vars passed in, using
  the {{PLACEHOLDER}} token format so they resolve at render time.
- Include a pr: none block and trigger only on main.
- Add a final validation stage that verifies all deployments completed successfully.
"""


# ── Public API ────────────────────────────────────────────────────────────────

def generate_deployment(reqs: list[dict[str, Any]]) -> dict[str, str]:
    """
    Returns { relative_path: file_content } for every deployment artifact.
    All files are Claude-generated from the parsed requirements.
    """
    global_vars = _merge_config_vars(reqs)
    files: dict[str, str] = {}

    # Per-service Bicep modules
    for req in reqs:
        slug = slugify(req["name"])
        content = _generate_bicep_module(req)
        files[f"{slug}/module.bicep"] = _prepend_banner(content)

    # Root orchestrator
    files["main.bicep"] = _prepend_banner(_generate_root_bicep(reqs, global_vars))

    # Shared pipeline
    files["azure-pipelines.yaml"] = _generate_pipeline_yaml(reqs, global_vars)

    return files


# ── Bicep module (per service) ────────────────────────────────────────────────

def _generate_bicep_module(req: dict[str, Any]) -> str:
    config_vars = req.get("config_vars", {})
    inputs = "\n".join(f"  - {i}" for i in req.get("inputs", []))
    outputs = "\n".join(f"  - {o}" for o in req.get("outputs", []))
    depends = ", ".join(req.get("depends_on", [])) or "none"

    config_block = "\n".join(
        f"  {k}: {v}" for k, v in config_vars.items()
    ) or "  (none)"

    user_prompt = f"""\
Generate a production-quality Azure Bicep MODULE for the following integration service.

Service name : {req['name']}
Source file  : {req['source']}

Description
───────────
{req.get('description', '')}

Inputs
──────
{inputs or '  (none)'}

Outputs
───────
{outputs or '  (none)'}

Config variables (declare each as a Bicep param with {{{{PLACEHOLDER}}}} default)
────────────────────────────────────────────────────────────────────────────────
{config_block}

Depends on
──────────
{depends}

Requirements
────────────
- targetScope = 'resourceGroup'
- Declare params for: environment (string), location (string = resourceGroup().location)
- Declare a param for every config variable listed above.
  Default value format:  param myParam string = '{{{{CONFIG_VAR_KEY}}}}'
- Provision ALL Azure resources needed to fulfil the description above.
  Do not leave placeholder TODOs — generate the actual resource definitions.
- Add a var resourcePrefix = '<slug>-${{environment}}'
- Tag every resource with environment and managedBy='integration-pipeline'
- Emit an output for every resource name and ID a downstream module may reference.
"""
    return generate(
        system_prompt=_BICEP_MODULE_SYSTEM,
        user_prompt=user_prompt,
        label=f"{req['name']} — module.bicep",
    )


# ── Root Bicep orchestrator ───────────────────────────────────────────────────

def _generate_root_bicep(
    reqs: list[dict[str, Any]],
    global_vars: dict[str, str],
) -> str:
    services_block = "\n\n".join(
        f"Service: {r['name']}\n"
        f"  Slug       : {slugify(r['name'])}\n"
        f"  Depends on : {', '.join(r.get('depends_on', [])) or 'none'}\n"
        f"  Config vars: {', '.join(r.get('config_vars', {}).keys()) or 'none'}"
        for r in reqs
    )

    global_vars_block = "\n".join(
        f"  {k}: {v}" for k, v in global_vars.items()
    ) or "  (none)"

    user_prompt = f"""\
Generate a production-quality Azure Bicep ROOT ORCHESTRATOR that imports the
following service modules and wires them together.

Each module is located at: ./<service-slug>/module.bicep

Services
────────
{services_block}

Shared config variables (across all services)
─────────────────────────────────────────────
{global_vars_block}

Requirements
────────────
- Declare shared params at the top (environment, location, plus any config var
  used by more than one module). Use {{{{PLACEHOLDER}}}} token for default values.
- Import every module using the Bicep 'module' keyword.
- Wire outputs from upstream modules as params to downstream modules
  where the dependency graph requires it (e.g. Service Bus connection string
  from the event bus module passed to the function module).
- Emit aggregated outputs at the bottom (one per deployed module).
- Do not re-declare params that are module-scoped only.
"""
    return generate(
        system_prompt=_BICEP_ROOT_SYSTEM,
        user_prompt=user_prompt,
        label="main.bicep (root orchestrator)",
    )


# ── azure-pipelines.yaml ──────────────────────────────────────────────────────

def _generate_pipeline_yaml(
    reqs: list[dict[str, Any]],
    global_vars: dict[str, str],
) -> str:
    services_block = "\n".join(
        f"  - name: {r['name']}\n"
        f"    slug: {slugify(r['name'])}\n"
        f"    dependsOn: [{', '.join(r.get('depends_on', [])) or 'none'}]"
        for r in reqs
    )

    vars_block = "\n".join(
        f"  {k}: {v}" for k, v in global_vars.items()
    ) or "  (none)"

    user_prompt = f"""\
Generate a production-quality azure-pipelines.yaml for deploying the following
integration services to Azure using Bicep.

Services (in dependency order)
──────────────────────────────
{services_block}

Pipeline variables (use $(VAR_NAME) syntax, values use {{{{PLACEHOLDER}}}} tokens)
────────────────────────────────────────────────────────────────────────────────
  ENVIRONMENT: {{{{ENVIRONMENT}}}}
  AZURE_SUBSCRIPTION: {{{{AZURE_SUBSCRIPTION}}}}
  RESOURCE_GROUP: {{{{RESOURCE_GROUP}}}}
{vars_block}

Bicep file locations
────────────────────
  Root orchestrator : output/deployment/main.bicep
  Per-service module: output/deployment/<slug>/module.bicep

Requirements
────────────
- One deployment stage per service, named Deploy_<PascalServiceName>.
- Each stage uses a deployment: job with the environment set to $(ENVIRONMENT).
- Honour the dependsOn relationships — deploy upstream services first.
- Each stage must have TWO steps:
    1. AzureCLI@2: Bicep what-if (az deployment group what-if)
    2. AzureCLI@2: Bicep deploy  (az deployment group create --mode Incremental)
- After all service stages, add a final Validate stage that verifies outputs
  from each deployment using az deployment group show.
- pr: none, trigger on main only, path filter: output/deployment/**
"""
    return generate(
        system_prompt=_PIPELINE_SYSTEM,
        user_prompt=user_prompt,
        label="azure-pipelines.yaml",
    )


# ── Helpers ───────────────────────────────────────────────────────────────────

def _merge_config_vars(reqs: list[dict[str, Any]]) -> dict[str, str]:
    merged: dict[str, str] = {}
    for req in reqs:
        for k, v in req.get("config_vars", {}).items():
            if k not in merged:
                merged[k] = v
    return merged


def _prepend_banner(content: str) -> str:
    return f"{GENERATED_BANNER}\n\n{content}"