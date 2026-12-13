// 수동 매매의 자동 손절·익절 설정 + 차트 선. 각각 두 방식:
//   (1) 평단 대비 %: 숫자로 지정 — 손절 평단 −x% 이하, 익절 평단 +y% 이상
//   (2) 라인: 차트에 수평선을 그어 지정([차트에 긋기] 후 차트 클릭, 끌어서 옮기기) — 손절 라인 미만, 익절 라인 이상
// 조건이 되면 서버가 보유 전량을 시장가로 한 번 팔고 둘 다 끈다(backend/app/manual_trade.py).
// 익절은 '절반 익절'로 둘 수 있다: 기준에서 절반을 팔고, 나머지는 고점 −t% 또는 익절 기준가 되밀림에 판다
// (그동안 item.trailing = {tp_level, peak, trail_pct} — 차트에 '트레일링' 선).
// final_pct(>0)면 나머지는 트레일링 대신 평단 +final% 이상에서 판다(item.trailing.final_level — '나머지 익절' 선).
// final_trail이면 둘 다 — 먼저 오는 쪽. 트레일링 바닥(trail_floor): tp 절반 익절 기준가 / avg 평단(본전).
// 지금 트레일링 매도선은 서버가 item.trailing.line으로 준다.
// 설정은 카드가 '초안(draft)'으로 들고 있다 — 폼과 차트 선이 같은 초안을 보고, 차트의 선을 끌면
// 그 가격의 라인 방식으로 바뀐다. 긋는 중(pick)인 쪽도 초안이 들고 있다. [저장]해야 서버에 반영된다.
import React, { useEffect, useMemo, useState } from 'react'
import { useStore } from '../store'
import { roundToTick } from '../candleZone'

const fmt = (n) => Math.round(Number(n || 0)).toLocaleString('ko-KR')
// 화면 순서: 익절(위) → 손절(아래). 차트에서 익절선이 손절선보다 위에 있는 것과 맞춘다.
const SIDES = [
  { key: 'take_profit', name: '익절', sign: '+', color: '#2e7d32', defaultPct: 10 },
  { key: 'stop', name: '손절', sign: '−', color: '#d32f2f', defaultPct: 5 },
]
const ruleOf = (r, pct) => ({
  enabled: !!r?.enabled, mode: r?.mode || 'pct', pct: r?.pct ?? pct, price: r?.price || 0,
  partial: !!r?.partial, trail_pct: r?.trail_pct ?? 5, final_pct: r?.final_pct ?? 0,
  final_trail: !!r?.final_trail, trail_floor: r?.trail_floor || 'tp',
})
// 서버에 보낼 모양(폼 문자열 → 숫자).
export const ruleBody = (r) => ({
  enabled: r.enabled, mode: r.mode, pct: Number(r.pct), price: Number(r.price) || 0,
  partial: !!r.partial, trail_pct: Number(r.trail_pct) || 5,
  final_pct: r.partial ? Number(r.final_pct) || 0 : 0,
  final_trail: !!r.partial && Number(r.final_pct) > 0 && !!r.final_trail,
  trail_floor: r.trail_floor || 'tp',
})
// 나머지 매도 방식: final(평단 +%에서 전량) / trail(트레일링) / both(먼저 오는 쪽)
const restMode = (r) => (Number(r.final_pct) > 0 ? (r.final_trail ? 'both' : 'final') : 'trail')
// 부분 익절 뒤 남은 절반의 트레일링 매도선(서버 계산값; 예전 서버면 고점 −t% 와 익절 기준가 중 높은 쪽). 없으면 null.
export const trailLevel = (t) => {
  if (!t) return null
  if (t.line != null) return t.line || null
  if (t.final_pct > 0) return null
  return Math.max(t.peak * (1 - t.trail_pct / 100), t.tp_level)
}
const fromItem = (exits) => ({
  stop: ruleOf(exits?.stop, 5),
  take_profit: ruleOf(exits?.take_profit, 10),
})

// 발동 가격. 비율 방식은 평단이 있어야 정해진다.
// 손절·익절이 쓰는 평단. 권리락 보정 중(서버 item.ex_adjust)이면 계좌 평단 ÷ (1+배정).
export function exitAvg(item) {
  if (item.position_verified === false) return 0
  return Number(item.ex_adjust?.avg || item.position?.avg_price || 0)
}

export function exitLevel(rule, avg, side) {
  if (rule.mode === 'price') return Number(rule.price) > 0 ? Number(rule.price) : null
  const pct = Number(rule.pct)
  if (!(avg > 0) || !(pct > 0)) return null
  return side === 'stop' ? avg * (1 - pct / 100) : avg * (1 + pct / 100)
}

// 현재가가 이미 조건을 넘었는가(저장하면 정규장에서 곧바로 팔린다).
function crossed(rule, level, price, side) {
  if (!rule.enabled || level == null || !(price > 0)) return false
  if (side === 'take_profit') return price >= level
  return rule.mode === 'price' ? price < level : price <= level
}

// 카드가 쓰는 초안 훅. 서버 값이 바뀌면(다른 화면·자동 해제) 편집 중이 아닐 때만 따라간다.
export function useExitDraft(item) {
  const serverKey = JSON.stringify(item.exits || {})
  const [draft, setDraft] = useState(() => fromItem(item.exits))
  const [dirty, setDirty] = useState(false)
  const [pick, setPick] = useState(null)  // 차트에 긋는 중인 쪽('stop' | 'take_profit')
  useEffect(() => {
    if (!dirty) setDraft(fromItem(item.exits))
  }, [serverKey]) // eslint-disable-line react-hooks/exhaustive-deps
  const update = (side, patch) => {
    setDraft((d) => ({ ...d, [side]: { ...d[side], ...patch } }))
    setDirty(true)
  }
  const reset = () => {
    setDraft(fromItem(item.exits))
    setDirty(false)
    setPick(null)
  }
  // 차트를 눌러 긋는다(호가 단위로 맞춤).
  const drawAt = (price) => {
    if (!pick) return
    update(pick, { mode: 'price', price: roundToTick(price), enabled: true })
    setPick(null)
  }
  return { draft, dirty, update, reset, setDirty, pick, setPick, drawAt }
}

// 차트에 넘길 선(켜진 것만) + 평단선. 손절·익절 선은 끌 수 있다.
export function useExitLines(draft, avg, trailing = null, avgTitle = '평단') {
  const trailKey = JSON.stringify(trailing || null)
  return useMemo(() => {
    const lines = []
    const drag = []
    if (avg > 0) lines.push({ price: avg, color: '#888', title: avgTitle, dashed: true })
    if (trailing?.final_pct > 0 && trailing.final_level) lines.push({ price: trailing.final_level, color: '#2e7d32', title: '나머지 익절', dashed: true })
    if (trailing && trailLevel(trailing)) lines.push({ price: trailLevel(trailing), color: '#2e7d32', title: '트레일링', dashed: true })
    SIDES.forEach((s) => {
      const rule = draft[s.key]
      const level = exitLevel(rule, avg, s.key)
      if (!rule.enabled || level == null) return
      const title = (rule.mode === 'price' ? `${s.name} 라인` : `${s.name} ${s.sign}${rule.pct}%`)
        + (s.key === 'take_profit' && rule.partial ? '(절반)' : '')
      lines.push({ price: level, color: s.color, title, dragId: s.key })
      drag.push({ id: s.key, price: level })
    })
    return { lines, drag }
  }, [draft, avg, trailKey, avgTitle]) // eslint-disable-line react-hooks/exhaustive-deps
}

export default function ManualExits({ account, code, position, verified, tick, exitDraft, trailing = null, exAdjust = null }) {
  const { actions } = useStore()
  const { draft, dirty, update, reset, setDirty, pick, setPick } = exitDraft
  const [msg, setMsg] = useState('')
  const [busy, setBusy] = useState(false)
  const avg = verified ? Number(exAdjust?.avg || position?.avg_price || 0) : 0
  const price = tick?.price

  // 라인 방식으로 바꿀 때 아직 그은 선이 없으면 바로 긋기 모드로 들어간다.
  const setMode = (s, mode) => {
    update(s.key, { mode })
    if (mode === 'price' && !(Number(draft[s.key].price) > 0)) setPick(s.key)
    else if (pick === s.key) setPick(null)
  }

  const problems = SIDES.flatMap((s) => {
    const r = draft[s.key]
    if (!r.enabled) return []
    if (r.mode === 'price' && !(Number(r.price) > 0)) return [`차트에 ${s.name} 라인을 그으세요.`]
    const high = s.key === 'stop' ? 100 : 1000
    if (r.mode === 'pct' && !(Number(r.pct) > 0 && Number(r.pct) < high)) return [`${s.name} 비율은 0 초과 ${high}% 미만이어야 합니다.`]
    const finalOn = Number(r.final_pct) > 0
    if (s.key === 'take_profit' && r.partial && restMode(r) !== 'final' && !(Number(r.trail_pct) > 0 && Number(r.trail_pct) < 50)) return ['트레일링 비율은 0 초과 50% 미만이어야 합니다.']
    if (s.key === 'take_profit' && r.partial && finalOn && r.mode === 'pct' && !(Number(r.final_pct) > Number(r.pct))) return ['나머지 익절 비율은 절반 익절 비율보다 커야 합니다.']
    return []
  })
  const lo = draft.stop.enabled ? exitLevel(draft.stop, avg, 'stop') : null
  const hi = draft.take_profit.enabled ? exitLevel(draft.take_profit, avg, 'take_profit') : null
  if (lo != null && hi != null && lo >= hi) problems.push('손절 가격은 익절 가격보다 낮아야 합니다.')

  const save = async () => {
    const hits = SIDES.filter((s) => crossed(draft[s.key], exitLevel(draft[s.key], avg, s.key), price, s.key))
    if (hits.length && !window.confirm(
      `현재가 ${fmt(price)}원이 이미 ${hits.map((s) => s.name).join('·')} 조건을 넘었습니다.\n`
      + '저장하면 정규장 중 곧바로 보유 전량이 시장가로 매도됩니다. 저장할까요?')) return
    setBusy(true)
    try {
      await actions.setManualExits(account, code, ruleBody(draft.stop), ruleBody(draft.take_profit))
      setDirty(false)
      setMsg('자동 손절·익절 저장됨')
    } catch (e) {
      setMsg(String(e.message || e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="manual-exits">
      <div className="panel-title">자동 손절·익절</div>
      {exAdjust && verified && (
        <div className="exit-note">
          권리락({exAdjust.ex_date}) 보정 중 — 신주 상장 전까지 평단 {fmt(position?.avg_price)}원 ÷ {exAdjust.factor}
          = {fmt(exAdjust.avg)}원 기준
        </div>
      )}
      {SIDES.map((s) => {
        const r = draft[s.key]
        const level = exitLevel(r, avg, s.key)
        const cmp = s.key === 'take_profit' ? '이상' : r.mode === 'price' ? '미만' : '이하'
        return (
          <div key={s.key} className={`exit-row exit-${s.key}`}>
            <label className="checkfield">
              <input type="checkbox" checked={r.enabled} onChange={(e) => update(s.key, { enabled: e.target.checked })} />
              <span style={{ color: s.color }}>{s.name}</span>
            </label>
            <select value={r.mode} onChange={(e) => setMode(s, e.target.value)} aria-label={`${s.name} 방식`}>
              <option value="pct">평단 대비 %</option>
              <option value="price">{s.name} 라인(차트)</option>
            </select>
            {r.mode === 'pct' ? (
              <span className="exit-input">
                {s.sign}<input type="number" min="0.1" step="0.1" value={r.pct}
                  onChange={(e) => update(s.key, { pct: e.target.value })} aria-label={`${s.name} 비율`} />%
              </span>
            ) : (
              <button type="button" className={`draw-btn${pick === s.key ? ' on' : ''}`}
                style={pick === s.key ? { borderColor: s.color, color: s.color } : undefined}
                onClick={() => setPick(pick === s.key ? null : s.key)}>
                {pick === s.key ? '차트를 누르세요 · 취소' : Number(r.price) > 0 ? '다시 긋기' : '차트에 긋기'}
              </button>
            )}
            <span className="hint">
              {level == null ? (r.mode === 'pct' ? '평단 확인 후 계산' : '') : `${fmt(level)}원 ${cmp}`}
              {/* 라인 방식은 그 선이 평단에서 몇 % 떨어졌는지도 보인다(비율 방식은 입력값이 곧 %). */}
              {r.mode === 'price' && level != null && avg > 0 && (
                <span className={`exit-vs-avg ${level >= avg ? 'up' : 'down'}`}>
                  {' · 평단 '}{((level - avg) / avg * 100).toLocaleString('ko-KR', { minimumFractionDigits: 1, maximumFractionDigits: 1, signDisplay: 'exceptZero' })}%
                </span>
              )}
            </span>
            {s.key === 'take_profit' && (
              <div className="checkfield exit-partial">
                <label title="익절 기준에서 보유의 절반을 팔고, 나머지는 아래 방식으로 판다(그동안 손절도 계속 본다)">
                  <input type="checkbox" checked={!!r.partial} onChange={(e) => update(s.key, { partial: e.target.checked })} />
                  절반 익절
                </label>
                {r.partial && (
                  <>
                    <span className="exit-input">
                      · 나머지{' '}
                      <select value={restMode(r)} aria-label="나머지 매도 방식"
                        onChange={(e) => {
                          const m = e.target.value
                          const final = Number(r.final_pct) > 0 ? r.final_pct : (r.mode === 'pct' ? Number(r.pct) * 2 || 20 : 20)
                          update(s.key, m === 'trail' ? { final_pct: 0, final_trail: false }
                            : { final_pct: final, final_trail: m === 'both' })
                        }}>
                        <option value="final">평단 +%에서 전량</option>
                        <option value="trail">고점 대비 트레일링</option>
                        <option value="both">+%에서 전량 또는 트레일링</option>
                      </select>
                    </span>
                    {restMode(r) !== 'trail' && (
                      <span className="exit-input">+<input type="number" min="0.5" step="0.5" value={r.final_pct}
                        onChange={(e) => update(s.key, { final_pct: e.target.value })} aria-label="나머지 익절 비율" />%</span>
                    )}
                    {restMode(r) !== 'final' && (
                      <span className="exit-input">고점 −<input type="number" min="0.5" step="0.5" value={r.trail_pct}
                        onChange={(e) => update(s.key, { trail_pct: e.target.value })} aria-label="트레일링 비율" />%</span>
                    )}
                    {restMode(r) !== 'final' && (
                      <span className="exit-input">바닥
                        <select value={r.trail_floor} aria-label="트레일링 바닥"
                          onChange={(e) => update(s.key, { trail_floor: e.target.value })}>
                          <option value="avg">본전(평단)</option>
                          <option value="tp">익절 기준가</option>
                        </select>
                      </span>
                    )}
                  </>
                )}
              </div>
            )}
          </div>
        )
      })}
      {trailing && trailing.final_pct > 0 && !trailLevel(trailing) && (
        <div className="exit-trailing">
          절반 익절 끝 · 남은 수량은 평단 +{trailing.final_pct}%
          {trailing.final_level ? ` (${fmt(trailing.final_level)}원)` : ''} 이상에서 전량, 그 전엔 손절선에서 손절
        </div>
      )}
      {trailing && trailLevel(trailing) && (
        <div className="exit-trailing">
          절반 익절 끝 · 남은 수량{trailing.final_pct > 0
            ? ` 평단 +${trailing.final_pct}%${trailing.final_level ? `(${fmt(trailing.final_level)}원)` : ''} 이상이면 전량, 아니면`
            : ''} 트레일링 — 고점 {fmt(trailing.peak)}원, 매도선 {fmt(trailLevel(trailing))}원
          (고점 −{trailing.trail_pct}% / {trailing.trail_floor === 'avg' ? '본전(평단)' : `익절 기준 ${fmt(trailing.tp_level)}원`} 중 높은 값)
        </div>
      )}
      <div className="exit-actions">
        <button className="save-btn" disabled={busy || !dirty || problems.length > 0} onClick={save}>저장</button>
        {dirty && <button className="ghost" disabled={busy} onClick={() => { reset(); setMsg('') }}>되돌리기</button>}
        {dirty && <span className="exit-dirty">저장 안 됨</span>}
      </div>
      {problems.length > 0 && <div className="input-err">{problems[0]}</div>}
      <div className="manual-stop-note">
        정규장 체결가로 판단 · 조건 충족 시 보유 전량(절반 익절이면 먼저 절반) 시장가 매도 후 손절·익절 모두 해제 ·
        라인은 [차트에 긋기] 후 차트를 눌러 긋고, 그은 선은 끌어서 옮깁니다(비율 선을 끌어도 라인으로 바뀜)
      </div>
      {msg && <div className="trade-msg">{msg}</div>}
    </div>
  )
}
