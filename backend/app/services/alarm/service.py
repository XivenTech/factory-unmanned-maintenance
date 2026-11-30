import asyncio
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional, List
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.device import Device
from app.models.alarm import Alarm
from app.models.alarm_event import AlarmEvent
from app.state_machine.alarm import AlarmStateMachine, AlarmState
from app.services.call.service import call_service
from app.services.ai.service import ai_service
from app.websocket.manager import websocket_manager

logger = logging.getLogger(__name__)

# 告警冷却期：同一设备同一指标在此时间内不重复触发新告警（单位：秒）
ALARM_COOLDOWN_SECONDS = 300  # 5 分钟

# 分级通知策略：定义各级别告警的通知动作
# "call"  → 语音电话外呼
# "sms"   → 短信（预留，当前 mock）
# "site"  → 站内通知（WebSocket 广播）
LEVEL_NOTIFICATION_POLICY = {
    "P1": ["call", "site"],       # 液压失压等紧急故障 → 电话外呼 + 站内广播
    "P2": ["call", "sms", "site"],# 电流过载/超温 → 电话 + 短信 + 站内广播
    "P3": ["site"],               # 设备离线/网络抖动 → 仅站内通知，不打骚扰电话
}


class AlarmService:
    """报警核心业务服务"""

    async def trigger_alarm(
        self,
        session: Session,
        device_code: str,
        title: str,
        level: str,
        metric_name: str,
        trigger_value: float,
        threshold: float,
        unit: str,
        message: str
    ) -> Optional[Alarm]:
        """
        触发设备报警：
        1. 幂等排重检查：若同设备同指标已处于活动报警状态，更新值并写审计事件（不重复外呼）
        2. 冷却期检查：已 RESOLVED 的告警，5 分钟内不重复创建（防复发风暴）
        3. 分级通知策略：P1 电话，P2 电话+短信，P3 仅站内通知
        4. 持久化存储 Alarm 与初始状态机事件
        5. 广播 WebSocket 触发前端大屏红光高亮告警
        6. 【异步旁路】非阻塞协程启动 AI 根因推导
        """
        stmt = select(Device).where(Device.code == device_code)
        device = session.execute(stmt).scalars().first()
        if not device:
            logger.warning(f"设备不存在: {device_code}")
            return None

        now = datetime.now(timezone.utc)

        # ── 检查活动报警（TRIGGERED / ACKNOWLEDGED / PROCESSING）──
        active_stmt = select(Alarm).where(
            Alarm.device_id == device.id,
            Alarm.metric_name == metric_name,
            Alarm.status.in_([AlarmState.TRIGGERED.value, AlarmState.ACKNOWLEDGED.value, AlarmState.PROCESSING.value])
        )
        existing_alarm = session.execute(active_stmt).scalars().first()
        if existing_alarm:
            # ⚠️ 修复：更新触发值的同时补写审计事件（原先静默更新违反留痕规则）
            old_value = existing_alarm.trigger_value
            existing_alarm.trigger_value = trigger_value
            existing_alarm.updated_at = now.replace(tzinfo=None)  # SQLite 存 naive
            audit_event = AlarmEvent(
                alarm_id=existing_alarm.id,
                event_type="VALUE_UPDATE",
                from_status=existing_alarm.status,
                to_status=existing_alarm.status,
                operator="ALARM_ENGINE",
                note=f"指标持续越限：{metric_name} 更新为 {trigger_value}{unit}（原值 {old_value}{unit}）"
            )
            session.add(audit_event)
            session.commit()
            return existing_alarm

        # ── 冷却期检查：RESOLVED 状态的相同告警在冷却期内不重复触发 ──
        cooldown_cutoff = (now - timedelta(seconds=ALARM_COOLDOWN_SECONDS)).replace(tzinfo=None)
        recent_resolved_stmt = select(Alarm).where(
            Alarm.device_id == device.id,
            Alarm.metric_name == metric_name,
            Alarm.status.in_([AlarmState.RESOLVED.value, AlarmState.CLOSED.value]),
            Alarm.updated_at >= cooldown_cutoff
        )
        recent_resolved = session.execute(recent_resolved_stmt).scalars().first()
        if recent_resolved:
            logger.info(
                f"【告警冷却】设备 {device_code} 指标 {metric_name} 在冷却期内（{ALARM_COOLDOWN_SECONDS}s），跳过重复触发"
            )
            return recent_resolved

        # ── 创建新报警 ──
        alarm = Alarm(
            device_id=device.id,
            title=title,
            level=level,
            status=AlarmState.TRIGGERED.value,
            metric_name=metric_name,
            trigger_value=trigger_value,
            threshold=threshold,
            unit=unit,
            message=message,
            ai_analysis_status="PENDING"
        )
        session.add(alarm)
        session.flush()

        # 记录初始流转事件
        event = AlarmEvent(
            alarm_id=alarm.id,
            event_type="TRIGGER",
            from_status=AlarmState.NORMAL.value,
            to_status=AlarmState.TRIGGERED.value,
            operator="ALARM_ENGINE",
            note=f"报警规则触发：{metric_name}={trigger_value}{unit} 越限 (阈值: {threshold}{unit})"
        )
        session.add(event)

        # 更新设备状态为 ALARMING
        device.status = "ALARMING"
        session.commit()
        session.refresh(alarm)

        logger.info(f"【报警中心】产生新告警 #{alarm.id}: [{level}] {title} (设备: {device.name})")

        # 广播报警事件至前端（所有级别均广播）
        await websocket_manager.broadcast(
            "alarm_created",
            {
                "alarm_id": alarm.id,
                "device_id": device.id,
                "device_name": device.name,
                "device_code": device.code,
                "title": alarm.title,
                "level": alarm.level,
                "status": alarm.status,
                "metric_name": alarm.metric_name,
                "trigger_value": alarm.trigger_value,
                "threshold": alarm.threshold,
                "unit": alarm.unit,
                "message": alarm.message,
                "created_at": alarm.created_at.isoformat()
            }
        )

        # ── 分级通知策略（修复 P3 离线直接打电话问题）──
        notify_actions = LEVEL_NOTIFICATION_POLICY.get(level, ["site"])
        logger.info(f"【分级通知】告警级别 {level}，执行通知动作: {notify_actions}")

        if "call" in notify_actions:
            # 主流程：电话语音通知外呼（第一优先级联系人）
            try:
                await call_service.initiate_alarm_call(session, alarm.id, priority=1)
            except Exception as e:
                logger.error(f"发起电话呼叫异常: {e}")

        if "sms" in notify_actions:
            # 预留：短信通知（P2 级别）
            logger.info(f"【短信通知】告警 #{alarm.id} [{level}] 短信通知（预留功能，待接入短信服务）")

        # 【异步旁路】AI 智能根因分析 (非阻塞后台协程)
        asyncio.create_task(ai_service.analyze_alarm_async(alarm.id))

        return alarm

    async def transition_alarm(
        self,
        session: Session,
        alarm_id: int,
        target_state: str,
        operator: str = "OPERATOR",
        note: str = ""
    ) -> Alarm:
        alarm = session.get(Alarm, alarm_id)
        if not alarm:
            raise ValueError(f"报警不存在: #{alarm_id}")

        return AlarmStateMachine.transition(
            session=session,
            alarm=alarm,
            target_state=target_state,
            operator=operator,
            note=note
        )


alarm_service = AlarmService()
