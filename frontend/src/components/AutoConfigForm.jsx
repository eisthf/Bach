import React, { useEffect, useState } from 'react'
import { useStore } from '../store'

// upper_limit_chase 파라미터 입력폼.
// 장전/MONITOR에서 편집, AUTO_TRADING 진입 시 잠금.
// 묶음(투자·진입·시나리오·익절·손절)별로 라벨 바로 옆에 입력칸을 둔다. 비율은 서버에 소수(0.05)로
// 저장하고 화면에서만 %(5)로 보이고 받는다.
const toPct = (v) => (v === '' || v == null || Number.isNaN(Number(v)) ? '' : +(Number(v) * 100).toFixed(4))
const fmt = (n) => Number(n || 0).toLocaleString('ko-KR')

export default function AutoConfigForm({ account, stock }) {
  const { actions } = useStore()
  const [cfg, setCfg] = useState(stock.config)
  const [saved, setSaved] = useState(false)
  const locked = stock.state === 'AUTO_TRADING'

  // 서버 상태가 바뀌면(다른 곳에서 갱신) 반영
  useEffect(() => {
    setCfg(stock.config)
  }, [stock.config])

  const setField = (k, v) => {
    setCfg((c) => ({ ...c, [k]: v }))
    setSaved(false)
  }
  const save = async () => {
    await actions.putConfig(account, stock.code, cfg)
    setSaved(true)
  }

  // % 입력칸: 화면 값 = 저장값 × 100
  const pct = (key, extra = {}) => (
    <input type="number" step="0.1" min="0" value={toPct(cfg[key])} disabled={locked || extra.disabled}
      onChange={(e) => setField(key, e.target.value === '' ? '' : Number(e.target.value) / 100)} />
  )
  const check = (key, label, title) => (
    <label className="checkfield" title={title}>
      <input type="checkbox" checked={!!cfg[key]} disabled={locked}
        onChange={(e) => setField(key, e.target.checked)} />
      <span>{label}</span>
    </label>
  )
  const p = toPct(cfg.ulc_p)
  const p1 = toPct(cfg.ulc_p1)
  const trailingOff = !cfg.ulc_trailing

  return (
    <div className={`auto-form ${locked ? 'locked' : ''}`}>
      <div className="panel-title">자동매매 설정</div>
      <div className="ulc-cfg">
        <fieldset>
          <legend>투자</legend>
          <label className="cfg-row">총 투자액
            <input type="number" step="100000" min="0" className="wide" value={cfg.max_buy_amount} disabled={locked}
              onChange={(e) => setField('max_buy_amount', Number(e.target.value))} />원
          </label>
          {check('ulc_first_buy_only', '1차 매수만 (추가 매수 없음)', '시나리오의 2차·3차 매수를 하지 않습니다. 1차에 쓰는 금액은 그대로입니다.')}
        </fieldset>

        <fieldset>
          <legend>진입</legend>
          <label className="cfg-row" title="당일 시가가 전일 종가(X)보다 이만큼 이상 높으면 매매하지 않습니다.">
            시가 갭이 {pct('ulc_w')}% 이상이면 진입 안 함
          </label>
          {check('ulc_allow_lower_open', '시가가 전일 종가 아래여도 진입(SC1)')}
          <label className="cfg-row" title="시가 단일가: 09:00 직전 실시간 예상체결가(0H)를 시가로 보고 진입·시나리오를 판단해, 1차 금액 ÷ 예상가 수량을 상한가 지정가로 냅니다. 단일가는 한 가격에 체결되므로 체결가 = 시가입니다. 못 산 잔량은 시가 확인 뒤 취소하고, 예상가가 없거나 진입 안 함 조건·경계 근처면 개장 뒤 아래 방식으로 삽니다.">
            1차 매수 주문
            <select value={cfg.ulc_first_buy_auction ? 'auction' : 'open'} disabled={locked}
              onChange={(e) => setField('ulc_first_buy_auction', e.target.value === 'auction')}>
              <option value="auction">시가 단일가 (예상가 수량·상한가 지정가)</option>
              <option value="open">개장 뒤</option>
            </select>
          </label>
          {cfg.ulc_first_buy_auction && (
            <label className="cfg-row cfg-sub">09:00
              <input type="number" min="3" max="120" step="1" value={cfg.ulc_auction_lead_sec ?? 20} disabled={locked}
                onChange={(e) => setField('ulc_auction_lead_sec', e.target.value === '' ? '' : Number(e.target.value))} />초 전에 주문
            </label>
          )}
          {cfg.ulc_first_buy_auction && (
            <label className="cfg-row cfg-sub" title="시가 확정은 랜덤엔드·VI로 09:00 뒤로 밀리고 그동안 예상가가 움직입니다. 예상 갭이 시나리오 경계(SC1/SC2·SC2/SC3·갭 상한) ± 이 값 안이면 단일가에 걸지 않고 개장 뒤 실제 시가로 판단합니다. 0이면 끔.">
              예상 갭이 경계 ±{pct('ulc_auction_margin')}%p 안이면 개장 뒤로
            </label>
          )}
          <label className="cfg-row cfg-sub">{cfg.ulc_first_buy_auction ? '못 내면 개장 뒤' : '개장 뒤 주문'}
            <select value={cfg.ulc_first_buy_ask3 ? 'ask3' : 'market'} disabled={locked}
              onChange={(e) => setField('ulc_first_buy_ask3', e.target.value === 'ask3')}>
              <option value="ask3">매도 3호가 지정가(IOC)</option>
              <option value="market">시장가</option>
            </select>
          </label>
          {check('use_3min_bar_timing', '3분봉 종가로 판단 (틱 대신)', '완성된 3분봉의 종가로만 매수·청산 조건을 봅니다.')}
        </fieldset>

        <fieldset>
          <legend>시나리오 <span className="muted">(시가 갭 = 시가 ÷ 전일 종가 − 1)</span></legend>
          <div className="cfg-sc">
            <div className="cfg-row"><b className="sc-tag sc1">SC1</b> 갭 {pct('ulc_p')}% 미만</div>
            <div className="cfg-row cfg-sub">2분할 · 2차 = 전일 종가 −{pct('ulc_q')}%</div>
          </div>
          <div className="cfg-sc">
            <div className="cfg-row"><b className="sc-tag sc2">SC2</b> 갭 {p}% 이상 {pct('ulc_p1')}% 미만</div>
            <div className="cfg-row cfg-sub muted">2분할 · 2차 = 전일 종가</div>
          </div>
          <div className="cfg-sc">
            <div className="cfg-row"><b className="sc-tag sc3">SC3</b> 갭 {p1}% 이상</div>
            <div className="cfg-row cfg-sub muted">3분할 · 2차 = 시가 −5%, 3차 = 시가 −9.75%</div>
          </div>
        </fieldset>

        <fieldset>
          <legend>익절</legend>
          <label className="cfg-row">평단 +{pct('ulc_tp')}% 에서 {cfg.ulc_trailing ? '절반 익절' : '전량 익절'}</label>
          <label className="cfg-row" title="0이면 위 익절 비율을 씁니다.">SC3: 평단 +{pct('ulc_sc3_tp')}% 에서 익절</label>
          {check('ulc_trailing', '절반 익절 후 나머지 트레일링')}
          <div className={`cfg-sub${trailingOff ? ' off' : ''}`}>
            {check('ulc_sc3_tp_all', 'SC3는 절반 없이 전량 익절', 'SC3(갭 큰 날)는 트레일링 없이 익절가에서 전량 매도합니다.')}
          </div>
          <label className={`cfg-row cfg-sub${trailingOff ? ' off' : ''}`}>트레일링: 고점 −{pct('ulc_t', { disabled: trailingOff })}% 에서 매도</label>
          <label className={`cfg-row cfg-sub${trailingOff ? ' off' : ''}`}>보장 익절: 평단 +{pct('ulc_g', { disabled: trailingOff })}% 에서 전량</label>
          <div className="cfg-note muted">상한가에 닿으면 전량 매도</div>
        </fieldset>

        <fieldset>
          <legend>손절</legend>
          <label className="cfg-row" title="분할 매수를 모두 마친 뒤부터 봅니다.">평단 −{pct('ulc_sl')}% 에서 손절
            <span className="muted">(분할 매수 완료 후)</span>
          </label>
          <label className="cfg-row" title="0이면 위 평단 기준을 씁니다.">SC3: 3차 매수가 −{pct('ulc_sc3_sl_last')}% 에서 손절</label>
          {check('ulc_stop_requires_below_prev_close', '전일 종가 아래일 때만 손절')}
          {check('ulc_manual_on_stop', '자동 매도 없이 수동 매매로 인계')}
        </fieldset>
      </div>
      <div className="auto-actions">
        <button disabled={locked} onClick={save} className="save-btn">
          설정 저장
        </button>
        {saved && <span className="saved-note">저장됨 ✓</span>}
        {locked && <span className="lock-note">자동매매 중 — 설정 잠금</span>}
        {!locked && <span className="muted">총 {fmt(cfg.max_buy_amount)}원</span>}
      </div>
    </div>
  )
}
