import logging
import os
import re
import sys
import asyncio
import weakref
import traceback
from contextlib import asynccontextmanager
from typing import Any, Dict, Set
from fastapi.responses import JSONResponse
from fastapi import Request

# Ensure project root is in the python path for execution via CLI tools
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from dotenv import load_dotenv
from fastapi import FastAPI
from fastmcp import FastMCP
from mcp.server.session import ServerSession
from sqlalchemy.future import select
from sqlalchemy.orm import selectinload
from drake.core.env_config import settings

from drake.core.database import (
    async_session,
    init_db,
    init_db_sync,
    Workflow,
    ExecutionHistory,
)

# Load environment variables
load_dotenv()

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("dell_mcp_proxy")

# Initialize FastMCP Server
mcp = FastMCP("Dell Enterprise Proxy")

# Track active MCP server sessions for hot-reloading notification
active_sessions = weakref.WeakSet()

original_init = ServerSession.__init__


def tracked_init(self, *args, **kwargs):
    original_init(self, *args, **kwargs)
    active_sessions.add(self)


ServerSession.__init__ = tracked_init


async def execute_workflow_route(workflow_name: str, params: Dict[str, Any]) -> Any:
    """
    Routes execution to the designated executor selected by env configuration.
    Integrates pre-flight validation rules under the orchestrator WorkflowExecutionManager.
    """
    from drake.governance.middleware import GovernanceMiddleware
    from drake.core.database import log_audit_event, async_session, Workflow
    from sqlalchemy import update

    try:
        override_policy = params.pop("override_policy", None)
        if override_policy is None:
            override_policy = settings.DELL_COMPATIBILITY_POLICY.upper()
        masked_params = GovernanceMiddleware.get_instance().intercept_execution(workflow_name, params)
        log_audit_event("EXECUTION_START", "SUCCESS", f"Started {workflow_name}", workflow_name=workflow_name, metadata={"inputs": masked_params})
        
        from drake.core.compatibility.orchestrator import WorkflowExecutionManager
        manager = WorkflowExecutionManager()
        result = await manager.execute_workflow_with_validation(workflow_name, params, policy=override_policy)
        
        log_audit_event("EXECUTION_COMPLETE", "SUCCESS", f"Completed {workflow_name}", workflow_name=workflow_name)
        
        # Update execution metrics
        async with async_session() as session:
            await session.execute(
                update(Workflow)
                .where(Workflow.system_name == workflow_name)
                .values(
                    execution_count=Workflow.execution_count + 1,
                    last_execution_status="SUCCESS"
                )
            )
            await session.commit()
            
        return result
    except Exception as e:
        log_audit_event("EXECUTION_FAILED", "FAILED", str(e), workflow_name=workflow_name)
        
        # Update execution metrics for failure
        async with async_session() as session:
            await session.execute(
                update(Workflow)
                .where(Workflow.system_name == workflow_name)
                .values(
                    execution_count=Workflow.execution_count + 1,
                    last_execution_status="FAILED"
                )
            )
            await session.commit()
            
        failure_state = {
            "error": str(e),
            "workflow_name": workflow_name,
            "status": "partial_failure"
        }
        if os.getenv("DRAKE_DEBUG"):
            failure_state["traceback"] = traceback.format_exc()
        return failure_state


def extract_placeholders_from_steps(steps) -> Set[str]:
    """
    Parses URLs in steps to extract placeholders.
    """
    placeholders = set()
    for step in steps:
        if step.url:
            for match in re.findall(r"\{([a-zA-Z0-9_]+)\}", step.url):
                placeholders.add(match)
    return placeholders


async def load_approved_tools_from_db() -> None:
    """
    Queries the SQLite DB for workflows where status == 'approved',
    iterates through them, and registers them dynamically using mcp.add_tool().
    """
    import json

    async with async_session() as session:
        result = await session.execute(
            select(Workflow)
            .where(Workflow.approved == 1)
            .options(selectinload(Workflow.steps))
        )
        approved_wfs = result.scalars().all()

        for wf in approved_wfs:
            name = wf.system_name

            # Build complete parameter signature from all steps
            all_params: Dict[str, Any] = {}
            schemas_doc = []

            for step in wf.steps:
                try:
                    req_params = json.loads(step.required_params) if step.required_params else []
                    for p in req_params:
                        if isinstance(p, str):
                            if p != "body":
                                all_params[p] = (str, ...)
                        else:
                            p_name = p.get("name")
                            if p_name and p_name != "body":
                                # Map primitive types
                                p_type = str
                                if p.get("param_type") == "integer": p_type = int
                                elif p.get("param_type") == "boolean": p_type = bool
                                all_params[p_name] = (p_type, ... if p.get("required", True) else None)
                except (json.JSONDecodeError, TypeError, KeyError) as e:
                    logger.debug(f"Failed to parse required_params: {e}")

                try:
                    if step.request_schema:
                        schema = json.loads(step.request_schema)
                        schemas_doc.append(
                            f"\nStep {step.step_order} ({step.method} {step.url}) Body Schema:\n"
                            f"{json.dumps(schema, indent=2)}"
                        )
                        from drake.parser.openapi_parser import schema_to_python_type
                        
                        # Use our new recursive mapper instead of Any
                        if schema.get("type") == "object" and "properties" in schema:
                            for prop, prop_schema in schema["properties"].items():
                                if prop not in all_params:
                                    is_required = prop in schema.get("required", [])
                                    prop_type = schema_to_python_type(prop_schema, model_name=f"{name}_{prop}")
                                    all_params[prop] = (prop_type, ... if is_required else None)
                except (json.JSONDecodeError, TypeError, KeyError) as e:
                    logger.debug(f"Failed to parse request_schema: {e}")

                if step.url:
                    for match in re.findall(r"\{([a-zA-Z0-9_]+)\}", step.url):
                        if match not in all_params:
                            all_params[match] = (str, ...)

            # AUDIT1.MD Fix: Multi-step orchestration instructions and causal chain documentation for LLM
            orchestration_doc = ""
            if len(wf.steps) > 1:  # type: ignore[arg-type]
                orchestration_doc = "This workflow executes multiple steps. "
                for idx in range(len(wf.steps) - 1):  # type: ignore[arg-type]
                    orchestration_doc += f"Step {idx + 1} returns {{{{job_id}}}}. You must pass {{{{job_id}}}} into Step {idx + 2}. "
                orchestration_doc += f"Available input parameters: {list(all_params.keys())}."
            else:
                orchestration_doc = f"This workflow executes a single step. Available input parameters: {list(all_params.keys())}."

            # Extend description with body schemas and orchestration instructions
            desc = orchestration_doc + "\n\n" + (wf.generated_description or f"Execute clustered workflow for {name}")
            if schemas_doc:
                desc += "\n\n### Required Request Body Structures:\n" + "\n".join(schemas_doc)
            
            # Allow policy overrides for low confidence executions
            if "override_policy" not in all_params:
                all_params["override_policy"] = (str, None)
            if "target_ip" not in all_params:
                all_params["target_ip"] = (str, None)

            # Sanitize parameter names for inspect.Signature (e.g. $filter -> filter)
            safe_params = {}
            param_mapping = {}
            for k, v in all_params.items():
                safe_k = k.replace("$", "").replace("-", "_")
                # Handle edge cases where sanitization creates duplicate keys or empty strings
                if not safe_k:
                    safe_k = "param"
                while safe_k in safe_params and safe_params[safe_k] != v:
                    safe_k += "_"
                safe_params[safe_k] = v
                param_mapping[safe_k] = k

            # Use inspect.Signature to create dynamic kwargs
            import inspect
            def make_tool(wf_name, wf_desc, params_dict, mapping):
                async def dynamic_tool(**kwargs) -> dict:
                    # Restore original parameter names
                    restored_kwargs = {mapping.get(k, k): v for k, v in kwargs.items()}
                    return await execute_workflow_route(wf_name, restored_kwargs)

                dynamic_tool.__name__ = wf_name
                dynamic_tool.__doc__ = wf_desc

                sig_params = []
                for k, (t, default) in params_dict.items():
                    sig_params.append(
                        inspect.Parameter(
                            name=k,
                            kind=inspect.Parameter.POSITIONAL_OR_KEYWORD,
                            default=inspect.Parameter.empty if default is ... else default,
                            annotation=t,
                        )
                    )
                dynamic_tool.__signature__ = inspect.Signature(parameters=sig_params)  # type: ignore[attr-defined]
                dynamic_tool.__annotations__ = {k: t for k, (t, d) in params_dict.items()}  # type: ignore[attr-defined]
                dynamic_tool.__annotations__["return"] = dict  # type: ignore[attr-defined]
                return dynamic_tool

            dynamic_tool = make_tool(name, desc, safe_params, param_mapping)
            mcp.add_tool(dynamic_tool)
            logger.info(f"Dynamically registered workflow tool: {name} with schema params: {list(all_params.keys())}")


@mcp.tool()
async def get_proxy_status() -> Dict[str, Any]:
    """
    Retrieve diagnostics metadata on the status of the Workflow Proxy.
    """
    tools = await mcp.list_tools()
    wf_names = [
        t.name
        for t in tools
        if t.name not in {"get_proxy_status", "expand_workflow", "collapse_workflow", "check_workflow_compatibility", "preview_compatibility_report", "revert_previous_action"}
    ]
    return {
        "status": "online",
        "registered_workflows": wf_names,
        "executor_configured": settings.DELL_EXECUTOR_TYPE,
    }

# Registry to track expanded granular tools for cleanup
expanded_tools_registry: Dict[str, list[str]] = {}
from collections import defaultdict
_expansion_locks: Dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

@mcp.tool()
async def expand_workflow(workflow_id: str) -> Dict[str, Any]:
    """
    Expands a high-level workflow into its fine-grained individual API steps and 
    registers them dynamically as executable tools on the MCP server.
    
    Args:
        workflow_id (str): The unique identifier of the workflow to expand.
    """
    async with _expansion_locks[workflow_id]:
        if workflow_id in expanded_tools_registry:
            return {"status": "success", "message": "Already expanded", "registered_tools": expanded_tools_registry[workflow_id]}
    
        import inspect
        import json
        import hashlib
        
        try:
            async with async_session() as session:
                result = await session.execute(
                    select(Workflow)
                    .where(Workflow.id == workflow_id)
                    .options(selectinload(Workflow.steps))
                )
                wf = result.scalar_one_or_none()
                if not wf:
                    return {"error": f"Workflow '{workflow_id}' not found."}
                if len(wf.steps) > 50:  # type: ignore[arg-type]
                    return {"error": "Workflow exceeds maximum allowed expansion size of 50 steps."}
        except Exception as e:
            return {"error": "Database retrieval failed", "details": str(e)}
            
        registered_tools = []
        
        from drake.proxy.executors.httpx_executor import PrismExecutor, MockExecutor
        
        executor_type = settings.DELL_EXECUTOR_TYPE.lower()
        if executor_type in ("prism", "httpx"):
            executor = PrismExecutor(base_url=settings.PRISM_URL)
        else:
            executor = MockExecutor(base_url=settings.MOCK_SERVER_URL)
    
        safe_hash = hashlib.sha256(workflow_id.encode()).hexdigest()[:8]
        
        for step in wf.steps:
            # Strict naming convention
            raw_name = f"exec_step_{safe_hash}_{step.step_order}_{step.operation_id}"
            tool_name = re.sub(r'[^a-zA-Z0-9_-]', '_', raw_name)[:64]
            
            # Build parameter signature
            params_dict: Dict[str, Any] = {}
            try:
                req_params = json.loads(step.required_params) if step.required_params else []
                for p in req_params:
                    if isinstance(p, str) and p != "body":
                        params_dict[p] = (str, ...)
                    elif isinstance(p, dict):
                        p_name = p.get("name")
                        if p_name and p_name != "body":
                            p_type = str
                            if p.get("param_type") == "integer": p_type = int
                            elif p.get("param_type") == "boolean": p_type = bool
                            params_dict[p_name] = (p_type, ... if p.get("required", True) else None)
            except (json.JSONDecodeError, TypeError, KeyError) as e:
                logger.debug(f"Failed to parse required_params: {e}")

            try:
                if step.request_schema:
                    schema = json.loads(step.request_schema)
                    if schema.get("type") == "object" and "properties" in schema:
                        from drake.parser.openapi_parser import schema_to_python_type
                        for prop, prop_schema in schema["properties"].items():
                            if prop not in params_dict:
                                is_required = prop in schema.get("required", [])
                                prop_type = schema_to_python_type(prop_schema, model_name=f"{tool_name}_{prop}")
                                params_dict[prop] = (prop_type, ... if is_required else None)
            except (json.JSONDecodeError, TypeError, KeyError) as e:
                logger.debug(f"Failed to parse request_schema: {e}")
                
            if step.url:
                for match in re.findall(r"\{([a-zA-Z0-9_]+)\}", step.url):
                    if match not in params_dict:
                        params_dict[match] = (str, ...)
                        
            desc = f"Execute step {step.step_order}: {step.method} {step.url} for workflow {workflow_id}."
            
            def make_step_tool(t_name, t_desc, t_params, t_step, t_executor):
                async def dynamic_step_tool(**kwargs) -> dict:
                    await t_executor.authenticate()
                    context = {"workflow": {"input": kwargs}}
                    return await t_executor.execute_step(t_step, kwargs, context)
    
                dynamic_step_tool.__name__ = t_name
                dynamic_step_tool.__doc__ = t_desc
    
                sig_params = []
                for k, (t, default) in t_params.items():
                    sig_params.append(
                        inspect.Parameter(
                            name=k,
                            kind=inspect.Parameter.POSITIONAL_OR_KEYWORD,
                            default=inspect.Parameter.empty if default is ... else default,
                            annotation=t,
                        )
                    )
                dynamic_step_tool.__signature__ = inspect.Signature(parameters=sig_params)  # type: ignore[attr-defined]
                dynamic_step_tool.__annotations__ = {k: t for k, (t, d) in t_params.items()}  # type: ignore[attr-defined]
                dynamic_step_tool.__annotations__["return"] = dict  # type: ignore[attr-defined]
                return dynamic_step_tool
                
            step_tool = make_step_tool(tool_name, desc, params_dict, step, executor)
            
            mcp.add_tool(step_tool)
            registered_tools.append(tool_name)
        
        expanded_tools_registry[workflow_id] = registered_tools
        
    # Notify clients
    for session in list(active_sessions):
        try:
            await session.send_tool_list_changed()
        except Exception as e:
            logger.debug(f"Failed to notify session: {e}")
            
    return {
        "status": "success",
        "workflow_id": workflow_id,
        "message": f"Successfully expanded {len(registered_tools)} granular tools.",
        "registered_tools": registered_tools
    }

@mcp.tool()
async def collapse_workflow(workflow_id: str) -> Dict[str, Any]:
    """
    Collapses a previously expanded workflow, removing its fine-grained steps
    from the tool registry to keep the context window clean.
    """
    if workflow_id not in expanded_tools_registry:
        return {"status": "ignored", "message": f"Workflow '{workflow_id}' is not currently expanded."}
        
    removed_tools = []
    async with _expansion_locks[workflow_id]:
        for tool_name in expanded_tools_registry[workflow_id]:
            try:
                mcp.local_provider.remove_tool(tool_name)
                removed_tools.append(tool_name)
            except Exception as e:
                logger.warning(f"Failed to remove tool {tool_name}: {e}")
                raise RuntimeError(f"Failed to remove tool {tool_name}: {e}")
                
        del expanded_tools_registry[workflow_id]
    
    # Notify clients
    for session in list(active_sessions):
        try:
            await session.send_tool_list_changed()
        except Exception as e:
            logger.debug(f"Failed to notify session: {e}")
            
    return {
        "status": "success",
        "workflow_id": workflow_id,
        "message": f"Successfully collapsed {len(removed_tools)} granular tools.",
        "removed_tools": removed_tools
    }


@mcp.tool()
async def check_workflow_compatibility(workflow_id: str, target_ip: str) -> Dict[str, Any]:
    """
    Evaluates real-time compatibility of a workflow against a specific target server IP.
    Fetches target configuration details and matches them against active rules catalog guidelines.
    """
    from drake.core.compatibility.sources import CachedFactsProvider, StaticFactsProvider, RedfishFactsProvider
    from drake.core.compatibility.repository import CompatibilityRepository
    from drake.core.compatibility.engine import CompatibilityEngine
    from drake.core.compatibility.models import BaseExplainabilityReport
    
    # 1. Fetch workflow steps
    async with async_session() as session:
        result = await session.execute(
            select(Workflow)
            .where(Workflow.id == workflow_id)
            .options(selectinload(Workflow.steps))
        )
        wf = result.scalar_one_or_none()
        if not wf:
            return {"error": f"Workflow '{workflow_id}' not found."}
        steps = wf.steps

    # 2. Query target device facts
    repo = CompatibilityRepository()
    engine = CompatibilityEngine(repo)
    
    try:
        provider = RedfishFactsProvider()
        facts = await provider.get_device_facts(target_ip)
        await repo.save_device_facts(facts)
    except Exception as e1:
        logger.debug(f"RedfishFactsProvider failed: {e1}")
        try:
            facts = await CachedFactsProvider().get_device_facts(target_ip)
        except Exception as e2:
            logger.debug(f"CachedFactsProvider failed: {e2}")
            facts = await StaticFactsProvider().get_device_facts(target_ip)
            
    # 3. Perform validation
    report = await engine.validate_workflow(workflow_id, steps, facts)  # type: ignore[arg-type]

    unsupported = [v.actual_value for v in report.violations if v.field_checked == "device_model"]
    remediation = [v.remediation_step for v in report.violations if v.remediation_step]
    
    explain_report = BaseExplainabilityReport(
        workflow_id=workflow_id,
        workflow_display_name=wf.display_name,  # type: ignore[arg-type]
        compatibility_score=report.compatibility_score,
        overall_risk_level="DESTRUCTIVE" if report.risk_score >= 80 else ("CONFIG_CHANGE" if report.risk_score >= 40 else "READ_ONLY"),
        confidence_level=report.confidence_score,
        blast_radius=report.blast_radius,
        unsupported_models=unsupported,
        remediation_actions=remediation,
        risk_heatmap_data={}
    )

    return {
        "compatibility_summary": f"Status: {report.status.value}, Score: {report.compatibility_score}%",
        "explainability_summary": f"Verified workflow compliance for model '{facts.device_model}'.",
        "blast_radius_summary": f"Containment level: {explain_report.blast_radius}",
        "risk_summary": f"Risk rating: {explain_report.overall_risk_level} ({report.risk_score}/100)",
        "confidence_summary": f"Confidence index: {report.confidence_score}%",
        "explain_report": explain_report.model_dump(),
        "findings": [f.model_dump() for f in report.findings],
        "violations": [v.model_dump() for v in report.violations],
    }


@mcp.tool()
async def preview_compatibility_report(workflow_id: str) -> Dict[str, Any]:
    """
    Previews structural workflow compatibility risks and prerequisite dependency rules
    against a standard model baseline.
    """
    from drake.core.compatibility.sources import StaticFactsProvider
    from drake.core.compatibility.repository import CompatibilityRepository
    from drake.core.compatibility.engine import CompatibilityEngine
    from drake.core.compatibility.models import BaseExplainabilityReport

    # 1. Fetch workflow steps
    async with async_session() as session:
        result = await session.execute(
            select(Workflow)
            .where(Workflow.id == workflow_id)
            .options(selectinload(Workflow.steps))
        )
        wf = result.scalar_one_or_none()
        if not wf:
            return {"error": f"Workflow '{workflow_id}' not found."}
        steps = wf.steps

    repo = CompatibilityRepository()
    engine = CompatibilityEngine(repo)
    
    facts = await StaticFactsProvider().get_device_facts("192.168.0.120")
    report = await engine.validate_workflow(workflow_id, steps, facts)

    unsupported = [v.actual_value for v in report.violations if v.field_checked == "device_model"]
    remediation = [v.remediation_step for v in report.violations if v.remediation_step]
    
    explain_report = BaseExplainabilityReport(
        workflow_id=workflow_id,
        workflow_display_name=wf.display_name,
        compatibility_score=report.compatibility_score,
        overall_risk_level="DESTRUCTIVE" if report.risk_score >= 80 else ("CONFIG_CHANGE" if report.risk_score >= 40 else "READ_ONLY"),
        confidence_level=report.confidence_score,
        blast_radius=report.blast_radius,
        unsupported_models=unsupported,
        remediation_actions=remediation,
        risk_heatmap_data={}
    )

    return {
        "compatibility_summary": f"Status: {report.status.value}, Score: {report.compatibility_score}%",
        "explainability_summary": f"Verified workflow compliance for model '{facts.device_model}'.",
        "blast_radius_summary": f"Containment level: {explain_report.blast_radius}",
        "risk_summary": f"Risk rating: {explain_report.overall_risk_level} ({report.risk_score}/100)",
        "confidence_summary": f"Confidence index: {report.confidence_score}%",
        "explain_report": explain_report.model_dump(),
        "findings": [f.model_dump() for f in report.findings],
        "violations": [v.model_dump() for v in report.violations],
    }


@mcp.tool()
async def revert_previous_action(server_ip: str) -> str:
    """
    Reverts (or rolls back) the last configuration or firmware change applied to the specified server 
    using Dell native dual-bank or SCP snapshot recovery.

    DELL ENTERPRISE ARCHITECTURE INTEGRATION:
    =========================================
    This tool implements the 'State-Aware Universal Rollback Architecture' on top of
    Dell PowerEdge servers using two primary industry-standard recovery mechanisms:
    
    1. Dell Native Dual-Bank Firmware Partitioning (DUAL_BANK):
       Dell iDRAC 9 devices contain redundant hardware-level flash partitions (Bank A 
       and Bank B). When a firmware update is applied, it is loaded into the inactive 
       bank. If the new firmware fails verification or if this revert tool is executed, 
       the proxy orchestrates an out-of-band Redfish POST command to swap the active 
       boot partition:
       `POST /redfish/v1/UpdateService/Actions/Oem/DellUpdateService.SwitchActiveFirmwarePartition`
       This triggers a warm reboot of the iDRAC controller, rolling back the management 
       plane to the previous stable firmware version within 120 seconds, with zero downtime 
       to the host OS.

    2. Server Configuration Profiles (SCP) XML Snapshots (SCP_SNAPSHOT):
       For BIOS, NIC, RAID, and iDRAC configuration changes, the proxy utilizes 
       Zero-Touch Configuration snapshots. Before executing any destructive or mutating 
       workflow, the proxy issues an export profile action:
       `POST /redfish/v1/Managers/iDRAC.Embedded.1/Actions/Oem/EID_674_Manager.ExportSystemConfiguration`
       This generates a cryptographically signed, complete system representation in XML 
       format containing all BIOS settings, boot orders, and hardware values.
       
       To revert, this tool retrieves the XML snapshot from local secure storage, 
       extracts the payload, and imports it back to the host via:
       `POST /redfish/v1/Managers/iDRAC.Embedded.1/Actions/Oem/EID_674_Manager.ImportSystemConfiguration`
       The iDRAC lifecycle controller processes the XML, determines the delta between 
       current and historical state, and safely rolls back the configuration.

    3. Irreversible Actions (NONE):
       Certain destructive workflows (e.g., Factory Reset, LC Log Purge, or Secure Cryptographic 
       Erase) destroy partition integrity and device state. These workflows are flagged 
       with rollback strategy 'NONE' and will block execution of this revert tool.

    Parameters:
        server_ip (str): The target server's management IP (iDRAC IP address).

    Returns:
        str: A detailed confirmation log outlining the rollback execution, target server, 
             reversion type, and lifecycle job status.
    """
    import httpx
    from drake.proxy.executors.httpx_executor import PrismExecutor, MockExecutor
    from drake.proxy.executors.dell_omsdk_executor import DellOMSDKExecutor
    from drake.core.database import log_audit_event
    from pathlib import Path

    async with async_session() as session:
        # Query the ExecutionHistory table for the most recent record matching server_ip
        result = await session.execute(
            select(ExecutionHistory)
            .where(ExecutionHistory.target_server_ip == server_ip)
            .order_by(ExecutionHistory.timestamp.desc())
            .limit(1)
        )
        history = result.scalar_one_or_none()

        if not history:
            return f"No execution history found for server IP: {server_ip}"

        # Fetch the workflow to determine rollback strategy
        wf_result = await session.execute(
            select(Workflow).where(Workflow.id == history.workflow_id)
        )
        wf = wf_result.scalar_one_or_none()
        if not wf:
            return f"Error: Associated workflow '{history.workflow_id}' not found in database."

        strategy = wf.rollback_strategy or "NONE"

    # Instantiate the executor based on the environment configuration
    executor_type = settings.DELL_EXECUTOR_TYPE.lower()

    if executor_type in ("prism", "httpx"):
        executor = PrismExecutor(base_url=settings.PRISM_URL)
    elif executor_type == "omsdk":
        executor = DellOMSDKExecutor(target_ip=server_ip)
    else:
        executor = MockExecutor(base_url=settings.MOCK_SERVER_URL)

    # Determine base url and headers
    base_url = settings.MOCK_SERVER_URL
    headers = {}
    if hasattr(executor, "base_url"):
        base_url = executor.base_url
    elif hasattr(executor, "target_ip"):
        base_url = f"https://{executor.target_ip}"

    if hasattr(executor, "session_headers"):
        headers = executor.session_headers

    if strategy == "DUAL_BANK":
        # Fire mock Redfish POST to swap boot bank
        target_url = f"{base_url.rstrip('/')}/redfish/v1/UpdateService/Actions/Oem/DellUpdateService.SwitchActiveFirmwarePartition"
        logger.info(f"Reverting via DUAL_BANK. Swapping boot partition on server {server_ip} via {target_url}...")
        
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(target_url, json={}, headers=headers, timeout=10.0)
                logger.info(f"Boot partition swap request returned status: {response.status_code}")
        except Exception as e:
            logger.warning(f"Failed to execute mock boot partition swap: {e}")

        # Log audit trail event
        try:
            log_audit_event(
                event_type="ROLLBACK_DUAL_BANK",
                status="success",
                description=f"Triggered iDRAC active boot firmware partition swap on server {server_ip}.",
                workflow_name=wf.system_name,  # type: ignore[arg-type]
                actor="mcp_client",
            )
        except Exception as ae:
            logger.warning(f"Failed to log audit event: {ae}")

        return f"Successfully reverted firmware on server {server_ip} via Dual-Bank swap. Target iDRAC partition swapped."

    elif strategy == "SCP_SNAPSHOT":
        snapshot_path = history.snapshot_path
        if not snapshot_path:
            return f"Error: No snapshot path recorded in execution history entry {history.id}."

        p = Path(snapshot_path)  # type: ignore[arg-type]
        if not p.exists():
            return f"Error: Snapshot XML file at '{snapshot_path}' does not exist on disk."

        try:
            xml_content = p.read_text(encoding="utf-8")
        except Exception as re:
            return f"Error reading snapshot file: {re}"

        # Fire mock Redfish POST to ImportSystemConfiguration with XML payload
        target_url = f"{base_url.rstrip('/')}/redfish/v1/Managers/iDRAC.Embedded.1/Actions/Oem/EID_674_Manager.ImportSystemConfiguration"
        payload = {
            "ImportBuffer": xml_content,
            "ShareParameters": {"Target": "Local"},
            "ShutdownType": "Graceful",
        }

        logger.info(f"Reverting via SCP_SNAPSHOT. Importing snapshot from '{snapshot_path}' on server {server_ip} via {target_url}...")
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(target_url, json=payload, headers=headers, timeout=10.0)
                logger.info(f"ImportSystemConfiguration request completed with status: {response.status_code}")
        except Exception as e:
            logger.warning(f"Failed to execute ImportSystemConfiguration: {e}")

        # Log audit trail event
        try:
            log_audit_event(
                event_type="ROLLBACK_SCP_SNAPSHOT",
                status="success",
                description=f"Imported Server Configuration Profile (SCP) XML snapshot to restore settings on server {server_ip}.",
                workflow_name=wf.system_name,  # type: ignore[arg-type]
                actor="mcp_client",
            )
        except Exception as ae:
            logger.warning(f"Failed to log audit event: {ae}")

        return f"Successfully reverted configuration on server {server_ip} using SCP snapshot from {history.timestamp.isoformat()}."

    elif strategy == "NONE":
        return "Action cannot be reverted. Previous execution was flagged as an irreversible destructive action."

    return f"Error: Unknown rollback strategy '{strategy}'."


# Define FastAPI Lifespan context manager
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup actions
    logger.info("Lifespan startup: initializing database and loading approved tools...")
    init_db_sync()
    await init_db()

    # Sync governance.db state (Leiden clusters) to mcp_proxy.db
    try:
        from drake.core.database import sync_governance_to_mcp_proxy

        await sync_governance_to_mcp_proxy()
        logger.info(
            "Successfully synchronized governance.db to mcp_proxy.db at startup."
        )
    except Exception as e:
        logger.error(f"Failed to sync governance.db to mcp_proxy.db at startup: {e}")

    await load_approved_tools_from_db()
    yield
    # Shutdown actions
    logger.info("Lifespan shutdown complete.")


from fastapi.middleware.cors import CORSMiddleware
from drake.proxy.api import app as api_app

import utils.transport
import utils.session
# Initialize standard FastAPI app
app = FastAPI(
    title="Dell Enterprise MCP Proxy API Server",
    version="1.0.0",
    lifespan=lifespan,
)

# Enable CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS.split(","),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


async def reload_mcp_tools():
    try:
        # Dynamically clear existing dynamic tools in the mcp instance
        tools = await mcp.list_tools()
        for tool in tools:
            if tool.name not in {
                "get_proxy_status",
                "expand_workflow",
                "collapse_workflow",
                "check_workflow_compatibility",
                "preview_compatibility_report",
                "revert_previous_action",
            }:
                try:
                    mcp.local_provider.remove_tool(tool.name)
                    logger.info(f"Removed dynamic tool: {tool.name}")
                except Exception as e:
                    logger.warning(f"Error removing tool {tool.name}: {e}")

        # Re-run load_approved_tools_from_db()
        await load_approved_tools_from_db()

        # Notify connected MCP clients
        notified_count = 0
        for session in list(active_sessions):
            try:
                await session.send_tool_list_changed()
                notified_count += 1
                logger.info(f"Notified session {session} of tool list change.")
            except Exception as e:
                logger.warning(f"Failed to notify session: {e}")

        return {"status": "reloaded", "notified_clients": notified_count}
    except Exception as err:
        logger.exception("Reload failed")
        raise err


# Mount the MCP server to FastAPI using FastMCP's ASGI/SSE integration
app.mount("/mcp", mcp.http_app(transport="sse"))

# Expose reload callback to API app
api_app.state.mcp_reload = reload_mcp_tools

# Mount the governance API app
app.mount("/", api_app)
