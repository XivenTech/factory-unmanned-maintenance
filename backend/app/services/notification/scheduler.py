import asyncio
import logging
from datetime import datetime, timezone
from typing import Dict
from app.core.config import settings
from app.database.session import SessionLocal
from app.models.call import CallRecord
from app.state_machine.notification import NotificationState

logger = logging.getLogger(__name__)


class NotificationScheduler:
    """外呼超时监听与智能升级调度器（进程重启安全版本）"""

    def __init__(self):
        # 内存中的 watchdog 任务表（进程重启后通过 recover_stale_calls 重建）
        self._watchdog_tasks: Dict[int, asyncio.Task] = {}

    def schedule_call_timeout_watchdog(self, call_record_id: int, timeout_seconds: int = 25):
        """为外呼记录挂载超时守护协程（幂等：已存在则跳过）"""
        if call_record_id in self._watchdog_tasks:
            return
        task = asyncio.create_task(self._watchdog_worker(call_record_id, timeout_seconds))
        self._watchdog_tasks[call_record_id] = task

    async def _watchdog_worker(self, call_record_id: int, timeout_seconds: int):
        """
        惰性超时守护：等待 timeout_seconds 后检查 DB 状态。
        若记录仍处于 CALLING，说明真正超时，触发升级。
        """
        try:
            await asyncio.sleep(timeout_seconds)
            await self._check_and_escalate(call_record_id)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"呼叫超时守护协程异常: {e}")
        finally:
            self._watchdog_tasks.pop(call_record_id, None)

    async def _check_and_escalate(self, call_record_id: int):
        """实际检查 DB 并触发超时升级"""
        db = SessionLocal()
        try:
            record = db.get(CallRecord, call_record_id)
            if record and record.status == NotificationState.CALLING.value:
                logger.info(
                    f"【呼叫超时守护】外呼记录 #{call_record_id} ({record.contact_name}) "
                    f"超时未接听，触发超时升级"
                )
                from app.services.call.service import call_service
                await call_service.handle_call_timeout_or_reject(db, call_record_id, is_timeout=True)
        finally:
            db.close()

    def cancel_watchdog(self, call_record_id: int):
        task = self._watchdog_tasks.pop(call_record_id, None)
        if task and not task.done():
            task.cancel()

    async def recover_stale_calls(self):
        """
        ⚠️ 修复：进程重启后调用此方法，扫描 DB 中残留的 CALLING 记录并重建 watchdog。
        采用惰性判定：根据 created_at + CALL_TIMEOUT_SECONDS 计算剩余等待时间，
        避免对已超时的记录再等 25 秒。
        """
        db = SessionLocal()
        try:
            from sqlalchemy import select
            stmt = select(CallRecord).where(CallRecord.status == NotificationState.CALLING.value)
            stale_records = db.execute(stmt).scalars().all()

            if not stale_records:
                return

            logger.warning(f"【启动恢复】发现 {len(stale_records)} 条残留 CALLING 记录，准备重建超时守护")
            timeout_seconds = settings.CALL_TIMEOUT_SECONDS
            now = datetime.now(timezone.utc)

            for record in stale_records:
                created = record.created_at
                # 兼容无时区 datetime（SQLite 存储的 naive datetime）
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)

                elapsed = (now - created).total_seconds()
                remaining = max(0.0, timeout_seconds - elapsed)

                if remaining == 0:
                    # 已经超时，直接异步触发（不再等待）
                    logger.info(f"【启动恢复】呼叫记录 #{record.id} 已超时 {elapsed:.0f}s，立即触发升级")
                    asyncio.create_task(self._check_and_escalate(record.id))
                else:
                    # 还未到超时时间，注册剩余等待时间的 watchdog
                    logger.info(
                        f"【启动恢复】呼叫记录 #{record.id} 还剩 {remaining:.0f}s 超时，重建 watchdog"
                    )
                    self.schedule_call_timeout_watchdog(record.id, int(remaining))
        except Exception as e:
            logger.error(f"恢复残留呼叫记录异常: {e}")
        finally:
            db.close()


notification_scheduler = NotificationScheduler()
