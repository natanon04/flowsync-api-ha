"""Strict read-only runtime derivation from Home Assistant state history."""
from datetime import datetime, timezone
from decimal import Decimal
import math


def _instant(value):
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, str):
        try:
            result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return None
    else:
        return None
    if result.tzinfo is None:
        return None
    return result.astimezone(timezone.utc)


def _finite_number(value):
    """Accept JSON numbers/PostgreSQL Decimal, never bools or numeric text."""
    if type(value) not in (int, float, Decimal):
        return None
    try:
        result = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def accumulate_runtime(history, start_at, end_at, current_state, current_changed):
    """Return active seconds only when history covers the full requested window.

    HA's history endpoint includes the state at the start unless
    ``skip_initial_state`` is requested. A missing start state, unknown state,
    invalid timestamp, out-of-window transition, or mismatch with the current
    state makes the total unknown; it is never treated as zero.
    """
    start = _instant(start_at)
    end = _instant(end_at)
    current_change = _instant(current_changed)

    def unknown(reason):
        return {'status': 'unknown', 'runtime_seconds': None, 'reason': reason}

    if start is None or end is None or end <= start:
        return unknown('ช่วงเวลาที่ขอไม่ถูกต้อง')
    if current_state not in ('on', 'off'):
        return unknown('สถานะปั๊มปัจจุบันไม่พร้อมหรือไม่ทราบ')
    if current_change is None or current_change > end:
        return unknown('เวลาการเปลี่ยนสถานะปั๊มปัจจุบันไม่พร้อมหรือใหม่กว่าประวัติ')
    if not isinstance(history, list) or len(history) != 1 or not isinstance(history[0], list) or not history[0]:
        return unknown('ไม่มีประวัติ state ปั๊มที่ใช้ตรวจช่วงเวลาได้')

    entries = history[0]
    parsed = []
    for item in entries:
        if not isinstance(item, dict):
            return unknown('ข้อมูลประวัติ state ผิดรูปแบบ')
        state = item.get('state')
        changed = _instant(item.get('last_changed'))
        if state not in ('on', 'off') or changed is None:
            return unknown('ประวัติมีช่วง state ไม่ทราบ/ผิดรูปแบบ')
        parsed.append((changed, state))
    if parsed != sorted(parsed, key=lambda item: item[0]):
        return unknown('เวลาประวัติ state ไม่เรียงตามลำดับ')
    if any(a_time == b_time and a_state != b_state
           for (a_time, a_state), (b_time, b_state) in zip(parsed, parsed[1:])):
        return unknown('ประวัติมีสถานะขัดกันในเวลาเดียวกัน')
    if parsed[0][0] > start:
        return unknown('ประวัติไม่ครอบคลุมเวลาเริ่มถังชุดปัจจุบัน')
    if parsed[-1][0] > end:
        return unknown('ประวัติมีเวลาที่อยู่หลังเวลาคำนวณ')
    if parsed[-1][0] != current_change:
        return unknown('ประวัติกับเวลาสถานะปัจจุบันไม่ตรงกัน')

    # The first HA history item is the state at the query start. If the
    # endpoint also returns earlier states, use the last one at/before start.
    state_at_start = next((state for changed, state in reversed(parsed) if changed <= start), None)
    if state_at_start not in ('on', 'off'):
        return unknown('ยืนยัน state เริ่มต้นของช่วงไม่ได้')

    cursor = start
    state = state_at_start
    active = 0.0
    for changed, next_state in parsed:
        if changed <= start:
            continue
        if changed > end:
            break
        if changed < cursor:
            return unknown('เวลาประวัติ state ย้อนกลับ')
        if state == 'on':
            active += (changed - cursor).total_seconds()
        cursor = changed
        state = next_state
    if state == 'on':
        active += (end - cursor).total_seconds()
    if state != current_state:
        return unknown('state ปัจจุบันไม่ตรงกับประวัติล่าสุด')
    if not math.isfinite(active) or active < 0:
        return unknown('คำนวณ runtime จากประวัติไม่ได้')
    return {'status': 'complete', 'runtime_seconds': active, 'reason': None}


def estimate_batch(rate, batch, runtime, now):
    """Build an estimate from an approved rate, known batch and full runtime."""
    now = _instant(now)

    def unavailable(reason):
        return {
            'depletion_forecast': None,
            'remaining_liters_estimate': None,
            'consumption_liters_estimate': None,
            'runtime_seconds': None,
            'observation_days': None,
            'confidence_status': 'unknown',
            'forecast_reason': reason,
        }

    if not isinstance(rate, dict):
        return unavailable('ข้อมูลอัตราสอบเทียบผิดรูปแบบ')
    if rate.get('status') != 'ready':
        return unavailable(rate.get('forecast_reason') or 'อัตราสอบเทียบยังไม่พร้อม')
    if now is None:
        return unavailable('เวลาคำนวณไม่ถูกต้อง')
    if not isinstance(batch, dict) or batch.get('full_batch') is not True:
        return unavailable('ยังไม่มีบันทึกเติมเต็มถังที่ยืนยันได้')
    volume = _finite_number(batch.get('solution_liters'))
    rate_ml_s = _finite_number(rate.get('rate_ml_per_second'))
    if volume is None or rate_ml_s is None:
        return unavailable('ปริมาณสารละลายหรืออัตราสอบเทียบไม่พร้อม')
    if volume <= 0 or rate_ml_s <= 0:
        return unavailable('ปริมาณสารละลายหรืออัตราสอบเทียบไม่พร้อม')
    batch_at = _instant(batch.get('actual_at'))
    effective = _instant(rate.get('effective_from'))
    if batch_at is None or batch_at > now:
        return unavailable('เวลาเติมสารละลายชุดปัจจุบันไม่ยืนยัน')
    if effective is None or batch_at < effective:
        return unavailable('การสอบเทียบนี้เริ่มหลังถังชุดปัจจุบัน จึงใช้คำนวณย้อนหลังไม่ได้')
    if not isinstance(runtime, dict) or runtime.get('status') != 'complete':
        reason = runtime.get('reason') if isinstance(runtime, dict) else None
        return unavailable(reason or 'ประวัติเวลาปั๊มไม่ครบ')
    seconds = _finite_number(runtime.get('runtime_seconds'))
    if seconds is None:
        return unavailable('runtime จากประวัติปั๊มไม่ถูกต้อง')
    if seconds < 0:
        return unavailable('runtime จากประวัติปั๊มไม่ถูกต้อง')

    elapsed = (now - batch_at).total_seconds()
    if seconds > elapsed:
        return unavailable('runtime มากกว่าช่วงเวลาตั้งแต่เติมถัง')
    used = seconds * rate_ml_s / 1000.0
    if not math.isfinite(used) or used > volume:
        return {
            **unavailable('runtime บ่งชี้ว่าใช้เกินปริมาณชุดนี้ ให้ตรวจการเติม/อัตราสอบเทียบ'),
            'runtime_seconds': seconds,
            'consumption_liters_estimate': used if math.isfinite(used) else None,
            'confidence_status': 'inconsistent',
        }
    remaining = max(0.0, volume - used)
    depletion = None
    reason = 'ยังไม่มีการเดินปั๊มในประวัติช่วงนี้ จึงยังคำนวณวันหมดไม่ได้'
    if used > 0 and elapsed > 0 and remaining > 0:
        projected_seconds = remaining * elapsed / used
        if math.isfinite(projected_seconds):
            try:
                depletion = datetime.fromtimestamp(now.timestamp() + projected_seconds, timezone.utc)
                reason = None
            except (OverflowError, OSError, ValueError):
                reason = 'ข้อมูลยังไม่พอสร้างวันที่คาดการณ์ที่แสดงผลได้'
    elif remaining == 0:
        reason = 'runtime ถึงปริมาณเต็มถังตามค่าประมาณ ให้ตรวจหน้างานและบันทึกการเติมใหม่'
    calibrated_at = _instant(rate.get('calibrated_at'))
    return {
        'depletion_forecast': depletion.isoformat() if depletion else None,
        'remaining_liters_estimate': remaining,
        'consumption_liters_estimate': used,
        'runtime_seconds': seconds,
        'observation_days': elapsed / 86400.0,
        'confidence_status': 'estimated_from_complete_history',
        'forecast_reason': reason,
        'batch_id': str(batch['id']) if batch.get('id') else None,
        'batch_actual_at': batch_at.isoformat(),
        'calibration_record_id': rate.get('record_id'),
        'calibrated_at': calibrated_at.isoformat() if calibrated_at else None,
        'runtime_source': batch.get('entity_id'),
        'runtime_history_complete': True,
        'physical_flow_confirmed': False,
    }
