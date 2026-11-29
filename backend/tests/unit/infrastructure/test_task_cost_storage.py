import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.domain.aggregates.task.cost_tracker import CostTracker as HistoricalCostTracker
from src.domain.task import CostTracker, Task
from src.infrastructure.database.models.agent_model import TaskModel
from src.infrastructure.repositories.sqlite_task_repo import SQLiteTaskRepository


async def test_historical_task_cost_json_and_old_import_round_trip(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'tasks.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(TaskModel.__table__.create)
        async with sessions() as db:
            repo = SQLiteTaskRepository(db)
            task = await repo.add(Task())
            historical = {
                "total_tokens": 125, "prompt_tokens": 100,
                "completion_tokens": 25, "total_cost": 0.05,
            }
            await db.execute(update(TaskModel).where(TaskModel.id == task.id).values(cost=historical))
            await db.commit()
        async with sessions() as db:
            repo = SQLiteTaskRepository(db)
            loaded = await repo.get_by_id(task.id)
            assert type(loaded.cost) is CostTracker is HistoricalCostTracker
            assert loaded.cost.to_dict() == historical
            original = loaded.cost
            loaded.add_cost(100, 50, pricing=(1.5, 2.0))
            await repo.update(loaded)
            assert original.to_dict() == historical
        async with sessions() as db:
            saved = await db.scalar(select(TaskModel.cost).where(TaskModel.id == task.id))
        assert saved["total_cost"] == pytest.approx(0.3)
        assert saved["total_tokens"] == 275
        assert saved["prompt_tokens"] == 200
        assert saved["completion_tokens"] == 75
    finally:
        await engine.dispose()
