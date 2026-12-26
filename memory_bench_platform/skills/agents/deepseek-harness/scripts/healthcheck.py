import json

from run_task import run


if __name__ == "__main__":
    result = run({"messages": [{"role": "user", "content": "Reply with OK."}]})
    result.pop("agent_answer", None)
    print(json.dumps(result))
