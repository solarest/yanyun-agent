"""应用层 - Skill ZIP 上传用例"""

import logging
from asyncio import CancelledError
from uuid import uuid4

from src.application.skills.storage import (
    SkillStorageError,
    SkillStorageService,
)
from src.domain.skills import ISkillRepository, SkillDef, parse_skill_md
from src.domain.skills.repository import SkillNameTakenError

logger = logging.getLogger(__name__)


class SkillUploadError(Exception):
    """Skill 上传业务错误"""


class SkillUploadService:
    """Skill ZIP 上传服务

    编排流程：ZIP 验证/存储 → 解析 SKILL.md → 持久化到数据库
    """

    def __init__(
        self,
        skill_repo: ISkillRepository,
        storage_service: SkillStorageService,
    ) -> None:
        self.skill_repo = skill_repo
        self.storage_service = storage_service

    async def upload(self, zip_bytes: bytes) -> SkillDef:
        """上传 ZIP 创建新 Skill。"""
        return await self._publish(zip_bytes, previous=None)

    async def reupload(self, skill_id: str, zip_bytes: bytes) -> SkillDef:
        """重新上传 ZIP 更新已有 Skill。

        Returns:
            SkillDef: 更新后的 Skill 实体

        Raises:
            SkillUploadError: 业务错误
        """
        previous = await self.skill_repo.get_by_id(skill_id)
        if previous is None:
            raise SkillUploadError(f"Skill '{skill_id}' 不存在")
        return await self._publish(zip_bytes, previous)

    async def _publish(self, zip_bytes: bytes, previous: SkillDef | None) -> SkillDef:
        try:
            new_dir, content = self.storage_service.save_zip(zip_bytes)
        except SkillStorageError as exc:
            raise SkillUploadError(str(exc)) from exc

        name, description = parse_skill_md(content)
        if not name:
            self.storage_service.remove(new_dir)
            raise SkillUploadError("SKILL.md 中未找到有效的标题（# 标题），请检查文件格式")

        retired_dir = previous.file_path if previous else ""
        try:
            if previous is None:
                return await self.skill_repo.add(SkillDef(
                    id=str(uuid4()), name=name, description=description, content=content,
                    file_path=new_dir,
                ))
            async with self.skill_repo.replacing_package(
                previous.id, name=name, description=description, content=content, file_path=new_dir
            ) as result:
                if result is None:
                    raise SkillUploadError(f"Skill '{previous.id}' 不存在")
                skill, retired_dir = result
            await self._retire(retired_dir)
            return skill
        except (Exception, CancelledError) as exc:
            # Cancellation can arrive on either side of the database commit.
            await self._retire(new_dir, retired_dir)
            if isinstance(exc, SkillNameTakenError):
                raise SkillUploadError(f"Skill 名称 '{name}' 已存在") from exc
            raise

    async def _retire(self, *directories: str) -> None:
        if not any(directories):
            return
        try:
            published = await self.skill_repo.package_paths()
            for directory in directories:
                if directory:
                    self.storage_service.remove(directory, published_paths=published)
        except Exception:
            # A failed reference check leaves the files available for recovery.
            logger.exception("Unable to retire Skill package directories")

    async def delete_with_files(self, skill_id: str) -> bool:
        """删除记录，提交后清理该次删除释放的目录。"""
        retired_dir = None
        try:
            async with self.skill_repo.removing_package(skill_id) as retired_dir:
                return retired_dir is not None
        finally:
            if retired_dir:
                await self._retire(retired_dir)
