from fastmcp import FastMCP, Context
from ...logger_config import get_logger
import asyncio
from typing import Dict, Any, Optional
import base64
import os
import uuid

from . import nsjail_runner

# Setup logging
logger = get_logger(__name__)

# --- Execution backend ---
# "nsjail": run code in an nsjail jail inside this container (plot capture and custom
#           images still use llm-sandbox). "docker": always use llm-sandbox.
SANDBOX_BACKEND = os.getenv("SANDBOX_BACKEND", "docker").lower()

# Container settings for the llm-sandbox (Docker) path, used for plots, custom images and
# SANDBOX_BACKEND=docker: no network, plus memory and process limits.
DOCKER_SANDBOX_RUNTIME_CONFIGS = {
    "network_mode": "none",
    "mem_limit": os.getenv("SANDBOX_DOCKER_MEMORY", "512m"),
    "memswap_limit": os.getenv("SANDBOX_DOCKER_MEMORY", "512m"),  # no swap on top of the limit
    "pids_limit": int(os.getenv("SANDBOX_DOCKER_PIDS_LIMIT", "64")),
}
if SANDBOX_BACKEND == "nsjail":
    if nsjail_runner.is_available():
        logger.info(
            f"nsjail backend is configured ({nsjail_runner.NSJAIL_BINARY}). Plot capture and "
            "custom images use the llm-sandbox Docker backend."
        )
    else:
        logger.error(
            f"SANDBOX_BACKEND is 'nsjail' but no nsjail binary was found at "
            f"{nsjail_runner.NSJAIL_BINARY}. Requests that need nsjail will be refused."
        )

# Import the sandbox
_llm_sandbox_err = None
LLM_SANDBOX_AVAILABLE = False
try:
    from llm_sandbox import ArtifactSandboxSession
    from llm_sandbox.exceptions import SandboxTimeoutError
    from llm_sandbox.data import ExecutionResult

    LLM_SANDBOX_AVAILABLE = True
    logger.info(
        "The 'llm-sandbox' package is available. Code execution tool will be enabled."
    )
except ImportError as imp_err:
    _llm_sandbox_err = imp_err
    logger.error(
        f"The 'llm-sandbox' package is not installed. Code execution tool will be unavailable: {imp_err}"
    )
    LLM_SANDBOX_AVAILABLE = False
    ArtifactSandboxSession = None
    SandboxTimeoutError = None
    ExecutionResult = None



def _run_code_in_sandbox_sync(
    code: str,
    language: str,
    generate_plot: bool,
    sandbox_image: Optional[str] = None,
    exec_timeout: int = 30,
) -> Dict[str, Any]:
    """
    Synchronous wrapper to run code in a new, isolated sandbox session.
    This function creates a sandbox, executes the code, and cleans up resources.
    """
    if not LLM_SANDBOX_AVAILABLE:
        logger.error(
            "The 'llm-sandbox' package is not installed. This tool is unavailable."
        )
        raise RuntimeError(
            "The 'llm-sandbox' package is not installed. This tool is unavailable."
        )

    session_params = {
        "execution_timeout": exec_timeout,
        # Enable plotting only for python and only if requested
        "enable_plotting": generate_plot and language.lower() == "python",
        "runtime_configs": dict(DOCKER_SANDBOX_RUNTIME_CONFIGS),
    }
    if sandbox_image:
        session_params["image"] = sandbox_image  # 'image' is the correct parameter name
        logger.info(f"Creating sandbox session using custom image: {sandbox_image}")
    else:
        session_params["lang"] = language.lower()
        logger.info(f"Creating sandbox session for language: {language}")

    try:
        # Use ArtifactSandboxSession to capture plots
        with ArtifactSandboxSession(**session_params) as session:
            logger.info(
                f"Executing {language} code in sandbox (Docker path):\n--- CODE ---\n{code}\n------------"
            )
            result: ExecutionResult = session.run(code)
            logger.info(
                f"Sandbox execution finished. Exit code: {result.exit_code}"
            )

            plots_data = []
            if result.plots:
                logger.info(
                    f"Captured {len(result.plots)} plots from sandbox execution."
                )
                # Directory to save plots, served by the static endpoint
                plots_dir = "/app/public/plots"
                os.makedirs(plots_dir, exist_ok=True)

                # Base URL for accessing the plots.
                # The public URL of the sandbox server should be provided via this env var
                # for plot URLs to be correctly resolved by the client (e.g., Streamlit app, browser).
                base_url_from_env = os.getenv("SANDBOX_MCP_SERVER_PUBLIC_URL")
                if base_url_from_env:
                    base_plot_url = f"{base_url_from_env.rstrip('/')}/static/plots"
                    logger.info(
                        f"Using configured SANDBOX_MCP_SERVER_PUBLIC_URL for plot URLs: {base_plot_url}"
                    )
                else:
                    # Fallback to a less reliable method with a warning.
                    # This might work in some local setups but will fail in others.
                    host = os.getenv("HOSTNAME", "localhost")
                    port = os.getenv("PORT", "8082")
                    base_plot_url = f"http://{host}:{port}/static/plots"
                    logger.warning(
                        f"SANDBOX_MCP_SERVER_PUBLIC_URL is not set. Falling back to constructing plot URL from HOSTNAME and PORT: {base_plot_url}. This may not be accessible by clients. Please set SANDBOX_MCP_SERVER_PUBLIC_URL (e.g., http://localhost:8082) in your environment for reliable plot rendering."
                    )

                for plot in result.plots:
                    file_extension = plot.format.value
                    plot_filename = f"{uuid.uuid4().hex}.{file_extension}"
                    plot_filepath = os.path.join(plots_dir, plot_filename)

                    # Decode base64 and save the plot
                    plot_bytes = base64.b64decode(plot.content_base64)
                    with open(plot_filepath, "wb") as f:
                        f.write(plot_bytes)

                    plot_url = f"{base_plot_url}/{plot_filename}"
                    logger.info(
                        f"Saved plot to {plot_filepath} and made available at {plot_url}"
                    )

                    # Append a dictionary containing both the raw data and the URL
                    plots_data.append(
                        {
                            "content_base64": plot.content_base64,
                            "format": file_extension,
                            "plot_url": plot_url,
                        }
                    )

            return {
                "stdout": result.stdout,
                "stderr": result.stderr,
                "exit_code": result.exit_code,
                "plots": plots_data,
            }
    except SandboxTimeoutError as e:
        logger.error(
            f"Sandbox execution timed out for language {language}: {e}", exc_info=True
        )
        raise TimeoutError(
            f"Code execution timed out after {exec_timeout} seconds."
        ) from e
    except Exception as e:
        logger.error(
            f"An unexpected error occurred during sandbox session for language {language}: {e}",
            exc_info=True,
        )
        raise RuntimeError(f"An unexpected error occurred in the sandbox: {e}") from e


EXEC_TIMEOUT_SECONDS = int(os.getenv("SANDBOX_EXEC_TIMEOUT_SECONDS", "30"))


def _nsjail_can_run(
    language: str, generate_plot: bool, sandbox_image: Optional[str]
) -> bool:
    """nsjail runs plain code; plot capture and custom images need the Docker backend."""
    if sandbox_image:
        return False
    if generate_plot and language.lower() == "python":
        return False
    return True


def register_tools(mcp: FastMCP):
    @mcp.tool()
    async def execute_code(
        ctx: Context,
        code: str,
        language: str = "python",
        generate_plot: bool = False,
        sandbox_image: Optional[str] = None,
        mcp_session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Executes a given snippet of code in a secure, isolated sandbox environment for a specified language.
        Supported languages are 'python', 'javascript', and 'shell'. Print results to standard output;
        stdout and stderr are returned.

        With the nsjail backend, the code runs in an nsjail jail: no network access, a minimal read-only
        filesystem, an unprivileged user, and limits on time, CPU, memory, processes and open files.
        Only the Python standard library is available in the jail. If 'generate_plot' is True (Python) or
        'sandbox_image' is set, the code runs in an llm-sandbox Docker container instead, which can
        capture matplotlib/seaborn plots and use the image's packages. That container also has
        no network access and memory and process limits.

        Args:
            ctx: FastMCP Context.
            code: A string containing the code to execute.
            language: The programming language of the code. Defaults to 'python'.
            generate_plot: If True and language is Python, enables plot capturing. Defaults to False.
            sandbox_image: Optional. The full URI of a custom Docker image to use for the sandbox. Overrides 'language'.
            mcp_session_id: Optional session ID for logging/context.

        Returns:
            A dictionary containing the execution result, stdout, stderr, and status.
        """
        await ctx.info(
            f"Received request to execute {language} code. Session: {mcp_session_id}"
        )

        use_nsjail = SANDBOX_BACKEND == "nsjail" and _nsjail_can_run(
            language, generate_plot, sandbox_image
        )
        if use_nsjail:
            # Fail closed: never silently downgrade to a weaker backend.
            if not nsjail_runner.is_available():
                err_msg = f"SANDBOX_BACKEND is 'nsjail' but no nsjail binary was found at {nsjail_runner.NSJAIL_BINARY}."
                logger.error(err_msg)
                await ctx.error(err_msg)
                return {"status": "error", "message": err_msg}
            if not nsjail_runner.supports_language(language):
                err_msg = f"The nsjail backend supports 'python', 'javascript' and 'shell', not '{language}'."
                await ctx.error(err_msg)
                return {"status": "error", "message": err_msg}
        elif not LLM_SANDBOX_AVAILABLE:
            err_msg = f"Code execution tool is not available because 'llm-sandbox' is not installed on the server: {_llm_sandbox_err}"
            logger.error(err_msg)
            await ctx.error(err_msg)
            return {"status": "error", "message": err_msg}

        try:
            if use_nsjail:
                logger.info("Using nsjail backend for code execution.")
                execution_result = await asyncio.to_thread(
                    nsjail_runner.run_in_nsjail, code, language, EXEC_TIMEOUT_SECONDS
                )
            else:
                logger.info("Using Docker backend (llm-sandbox) for code execution.")
                execution_result = await asyncio.to_thread(
                    _run_code_in_sandbox_sync, code, language, generate_plot, sandbox_image
                )

            if execution_result.get("exit_code") == 0:
                await ctx.info(
                    f"{language.capitalize()} code executed successfully in sandbox."
                )
                return {
                    "status": "success",
                    "stdout": execution_result.get("stdout"),
                    "stderr": execution_result.get("stderr"),
                    "plots": execution_result.get("plots", []),
                }
            else:
                await ctx.error(
                    f"Code execution in sandbox failed with exit code {execution_result.get('exit_code')}."
                )
                return {
                    "status": "error",
                    "message": "Code execution failed.",
                    "exit_code": execution_result.get("exit_code"),
                    "stdout": execution_result.get("stdout"),
                    "stderr": execution_result.get("stderr"),
                    "plots": execution_result.get("plots", []),
                }
        except Exception as e:
            error_message = f"An error occurred while executing the {language} code in the sandbox: {e}"
            logger.error(error_message, exc_info=True)
            await ctx.error(f"Sandbox execution failed: {e}")
            return {
                "status": "error",
                "message": f"Failed to execute {language} code in sandbox.",
                "details": str(e),
            }

    logger.info("Sandbox Code Execution MCP tool registered.")
