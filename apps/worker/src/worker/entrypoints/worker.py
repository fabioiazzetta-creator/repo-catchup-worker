import asyncio

import mistralai.workflows as workflows
from mistralai.workflows import run_worker


async def main() -> None:
    workflow_classes = workflows.discover_all_workflows_in_package("worker.workflows")
    await run_worker(workflow_classes)


if __name__ == "__main__":
    asyncio.run(main())
