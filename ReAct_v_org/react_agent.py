import asyncio
import json
import os

from status import AgentStatus


MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-flash")
TOOL_TIMEOUT_SECONDS = float(os.getenv("AGENT_TOOL_TIMEOUT_SECONDS","60"))


READ_ONLY_TOOLS = frozenset(
    {
        "calculator",
        "get_time",
        "read_file",
        "list_files",
        "list_directories",
        "list_directory",
        "search_file",
    }
)

WRITE_TOOLS = frozenset({
    "edit_file",
    "create_directory",
    "delete_directory",
    "create_file",
    "delete_file",
    "move_file",
    "copy_file",
    "rename_directory",
    "rename_file",
    "run_command",
})
# from checkpoint import CheckpointStore as checkpoint_store

def think(state: AgentStatus, client, tools: list) -> AgentStatus:
    """
    think function: thinking part responses of llm


    Raises:
        OSError: If the server process cannot be spawned.
    """

    print(f"\n===== STEP {state.step} THINK =====")

    response = client.chat.completions.create(
        model=MODEL,
        messages=state.messages,
        tools=tools
    )

    state.last_message = response.choices[0].message

    if not state.last_message.tool_calls:
        state.messages.append(state.last_message.model_dump())
        state.status = "END"
    else:
        state.status = "ACT"

    return state

async def act(state, session, confirm_tool=None):

    print(f"\n===== STEP {state.step} ACT =====")

    message = state.last_message

    # 保存 assistant 的 tool call
    state.messages.append(
        message.model_dump()
    )

    state.pending_results = []

    results = []
    pending_reads = []

    async def flush_reads():
        if not pending_reads:
            return

        batch = list(pending_reads)
        pending_reads.clear()

        batch_results = await asyncio.gather(
            *(
                call_tool_and_format_result(
                    session,
                    tool_call
                )
                for tool_call in batch
            )
        )

        results.extend(batch_results)

    for tool_call in message.tool_calls:

        tool_name = tool_call.function.name

        if tool_name in WRITE_TOOLS:
            await flush_reads()
            approved = False

            if confirm_tool is not None:
                approved = await confirm_tool(tool_call)

            if not approved:
                results.append({
                    "ok": False,
                    "tool_call_id": tool_call.id,
                    "result": None,
                    "error": "用户拒绝执行该写操作",
                })
                continue
        if tool_call.function.name in READ_ONLY_TOOLS:
            pending_reads.append(tool_call)
            continue

        await flush_reads()
        results.append(
            await call_tool_and_format_result(
                session,
                tool_call
            )
        )

    await flush_reads()

    state.pending_results = results

    state.status = "OBSERVE"

    return state

def observe(state):
    print(f"\n===== STEP {state.step} OBSERVE =====")

    for item in state.pending_results:
        print(
            f"[观察结果] {item['result']}"
        )

        content = json.dumps(
            item,
            ensure_ascii = False,
        )

        state.messages.append(
            {
                "role": "tool",
                "tool_call_id": item["tool_call_id"],
                "content": content,
            }
        )
    
    state.pending_results = []
    state.status = "THINK"

    return state

def convert_mcp_tools(response):
    """将MCP工具转换为OpenAI工具"""
    tools = []

    for tool in response.tools:
        tools.append(
            {
                "type": "function",
                "function": {
                            "name": tool.name,
                            "description": tool.description,
                            "parameters": tool.input_schema
                }
            }
        )

    return tools
    
async def call_mcp_tool(session, tool_call):
    """调用MCP工具"""
    tool_name = tool_call.function.name

    arguments = json.loads(
        tool_call.function.arguments or "{}"
    )
                        
    print(f"\n[调用工具] {tool_name}")

    print(f"[参数] {arguments}")

    result = await asyncio.wait_for(
        session.call_tool(tool_name, arguments),
        timeout=TOOL_TIMEOUT_SECONDS,
    )
    return result

async def call_tool_and_format_result(session, tool_call):
    # try:
    #     result = await call_mcp_tool(session, tool_call)
    #     result_text = str(result)
    # except (json.JSONDecodeError, asyncio.TimeoutError) as exc:
    #     result_text = f"工具调用失败: {type(exc).__name__}: {exc}"

    # print(
    #     f"[工具调用结果] {result_text}"
    # )

    # return {
    #     "tool_call_id": tool_call.id,
    #     "result": result_text
    # }

    try:
        result = await call_mcp_tool(session, tool_call)
        return {
            "ok": True,
            "tool_call_id": tool_call.id,
            "result": str(result),
            "error": None,
        }
    except (json.JSONDecodeError, asyncio.TimeoutError) as exc:
        return {
            "ok": False,
            "tool_call_id": tool_call.id,
            "result": None,
            "error": f"{type(exc).__name__}: {exc}",
        }

async def run_agent(state, 
                    client,
                    session, 
                    tools,
                    checkpoint_store,
                    task_id,
                    confirm_tool=None,
                    ):
    while state.status != "END":
        if state.step >= state.max_steps:
            print("达到最大执行步数")
            break

        state.step += 1

        if state.status == "THINK":
            state = think(
                state,
                client,
                tools
            )
        elif state.status == "ACT":
            state = await act(
                state,
                session,
                confirm_tool=confirm_tool,
            )
        elif state.status == "OBSERVE":
            state = observe(
                state
            )

        # 每一步都保存 checkpoint，方便断点续跑
        checkpoint_store.save(
            task_id,
            state
        )
        print(f"[checkpoint] saved at step {state.step} -> {task_id}.json")

    return state
