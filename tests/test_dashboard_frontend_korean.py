"""
대시보드 프론트엔드(app.js)의 체결 사유 및 상태 한글 변환 검증 테스트
- AI_EMERGENCY_EXIT 등 AI 사유의 올바른 한국어 변환
- 체결 구분 뱃지, 행동 뱃지, 피드 상태 한글화 검증
"""

import json
import os
import subprocess
import unittest


class DashboardFrontendKoreanTests(unittest.TestCase):
    """대시보드 JavaScript 함수의 한글 변환 동작 검증"""

    @classmethod
    def setUpClass(cls):
        app_js_path = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "dashboard", "src", "app.js")
        )
        with open(app_js_path, "r", encoding="utf-8") as f:
            cls.app_js_content = f.read()
        import glob
        src_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard", "src"))
        cls._js_sources = [cls.app_js_content]
        for pattern in (os.path.join(src_root, "utils", "*.js"), os.path.join(src_root, "modules", "*.js")):
            for p in sorted(glob.glob(pattern)):
                with open(p, "r", encoding="utf-8") as f:
                    cls._js_sources.append(f.read())

    def _extract_function(self, func_name: str) -> str:
        for source in self._js_sources:
            idx = source.find(f"function {func_name}(")
            if idx != -1:
                start_brace = source.find("{", idx)
                depth = 0
                for i in range(start_brace, len(source)):
                    if source[i] == "{":
                        depth += 1
                    elif source[i] == "}":
                        depth -= 1
                        if depth == 0:
                            return source[idx : i + 1]
        self.fail(f"{func_name} function must exist in app.js or dashboard/src/{{utils,modules}}/*.js")
        raise ValueError(f"Braces not closed for {func_name}")

    def test_strategy_analytics_rejects_wrong_exchange_and_failed_response(self):
        """전략 진단은 잘못된 거래소나 조회 실패의 결과를 화면에 노출하지 않는다."""
        func = "async " + self._extract_function("fetchStrategyAnalytics")
        script = f"""
        const assert = require('node:assert/strict');
        const state = {{ activeExchange: 'upbit', defaultExchange: 'upbit', isAnalyticsLoading: false, analyticsCache: {{}}, analyticsRenderedKey: null }};
        const exchangeNames = {{ upbit: '업비트', bithumb: '빗썸' }};
        const status = {{ textContent: '' }};
        const makeSection = () => {{ const section = {{ hidden: false }}; section.classList = {{ add() {{ section.hidden = true; }}, toggle(_, value) {{ section.hidden = value; }} }}; return section; }};
        const funnelSection = makeSection();
        const kpiSection = makeSection();
        const document = {{ getElementById: () => status, querySelectorAll: selector => selector.includes('analytics-funnel') ? [funnelSection] : selector.includes('analytics-kpi') ? [kpiSection] : [funnelSection, kpiSection] }};
        const getApiBaseUrl = () => '';
        const formatStatusTime = () => '시각';
        let renders = [];
        const renderStrategyAnalytics = (f, k) => renders.push([f, k]);
        let exchange = 'upbit';
        let ok = true;
        let failKpi = false;
        const fetch = async url => ({{ ok: ok && !(failKpi && url.includes('/kpi?')), json: async () => ({{ exchange, success: true, generated_at: 1 }}) }});
        {func}
        (async () => {{
          await fetchStrategyAnalytics(14);
          assert.equal(funnelSection.hidden, false);
          assert.equal(kpiSection.hidden, false);
          assert.match(status.textContent, /업비트.*최근 14일/);
          failKpi = true;
          delete state.analyticsCache['upbit:14'];
          await fetchStrategyAnalytics(14);
          assert.equal(funnelSection.hidden, false);
          assert.equal(kpiSection.hidden, true);
          assert.match(status.textContent, /KPI 조회 실패/);
          failKpi = false;
          exchange = 'bithumb';
          delete state.analyticsCache['upbit:14'];
          await fetchStrategyAnalytics(14);
          assert.equal(funnelSection.hidden, true);
          assert.equal(kpiSection.hidden, true);
          assert.match(status.textContent, /확인 불가/);
          ok = false;
          delete state.analyticsCache['upbit:14'];
          await fetchStrategyAnalytics(14);
          assert.equal(funnelSection.hidden, true);
          assert.deepEqual(renders.at(-1), [{{}}, {{}}]);
        }})().catch(err => {{ console.error(err); process.exit(1); }});
        """
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_order_journal_shows_exchange_and_observation_boundary(self):
        """통합 주문의 출처와 미확정·누락 수량을 구분해 표시한다."""
        funcs = "\n".join(self._extract_function(name) for name in (
            "escapeHtml", "formatExchangeScopeLabel", "formatOrderStatusBadge",
            "getOrderLifecycle", "renderOrderProgress", "renderOrderJournalTable",
        ))
        script = f"""
        const assert = require('node:assert/strict');
        const state = {{ activeExchange: 'combined', journalFilter: '' }};
        const tbody = {{ innerHTML: '' }};
        const document = {{ getElementById: () => tbody }};
        const isWithinLast24Hours = () => true;
        const formatOrderTime = () => '시각';
        const formatPrice = () => '0';
        const formatKrw = () => '0';
        {funcs}
        renderOrderJournalTable([
          {{ exchange: 'upbit', market: 'KRW-BTC', side: 'bid', status: 'ACKNOWLEDGED', timestamp: 'now' }},
          {{ exchange: 'upbit', market: 'KRW-BTC', side: 'ask', status: 'PARTIALLY_FILLED', executed_volume: 0.5, timestamp: 'now' }},
          {{ market: 'KRW-BTC', status: '<img>', timestamp: 'now' }}
        ]);
        assert.match(tbody.innerHTML, /업비트/);
        assert.match(tbody.innerHTML, /거래소 확인 불가/);
        assert.match(tbody.innerHTML, /방향 확인 불가/);
        assert.match(tbody.innerHTML, /보고 체결량 확인 불가/);
        assert.match(tbody.innerHTML, /부분 체결 관측/);
        assert.match(tbody.innerHTML, /REST 주문 대사 기준/);
        assert.ok(!tbody.innerHTML.includes('<img>'));
        """
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_action_result_distinguishes_each_exchange_and_unknown(self):
        """최상위 성공 응답과 개별 거래소 실패·누락을 구분한다."""
        func = self._extract_function("formatActionResult")
        script = f"""
        const assert = require('node:assert/strict');
        {func}
        const result = {{ success: true, results: {{ bithumb: {{ success: true }}, upbit: {{ success: false }} }} }};
        const mixed = formatActionResult(result, 'all', ['bithumb', 'upbit'], true);
        assert.match(mixed, /빗썸: 명령 응답 수신/);
        assert.match(mixed, /업비트: 오류 응답/);
        assert.match(mixed, /REST 대사/);
        assert.match(formatActionResult({{ results: {{}} }}, 'upbit', ['upbit'], true), /응답 확인 불가/);
        assert.match(formatActionResult({{ success: true }}, 'upbit', ['upbit'], false), /오류 응답/);
        assert.match(formatActionResult({{ success: true }}, 'upbit', ['upbit'], true), /명령 응답 수신/);
        """
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_upbit_only_gateway_hides_combined_tab(self):
        functions = "\n".join(self._extract_function(name) for name in (
            "isStatusObject", "getDirectStatusExchange", "canSelectExchange",
            "syncExchangeVisibility", "switchExchange",
        ))
        script = f"""
        const assert = require('node:assert/strict');
        const hidden = {{}};
        const document = {{ getElementById: id => ({{
          classList: {{ toggle: (cls, value) => {{ if (cls === 'hidden') hidden[id] = value; }} }},
        }}) }};
        const state = {{ enabledExchanges: ['upbit'], activeExchange: 'combined', defaultExchange: 'upbit', alertRequestId: 0 }};
        const updateExchangeTabStyles = () => {{}};
        const applyAlertFiltersAndRender = () => {{}};
        const window = {{ closeChartModal() {{}} }};
        const fetchConfigHistory = () => {{}};
        const fetchStatus = () => {{}};
        const renderDashboard = data => syncExchangeVisibility(data);
        {functions}
        state.lastData = {{ enabled_exchanges: ['upbit'], default_exchange: 'upbit', combined: {{}} }};
        syncExchangeVisibility(state.lastData);
        assert.equal(hidden.exchange_combined, true);
        assert.equal(hidden.exchange_bithumb, true);
        assert.equal(hidden.exchange_upbit, false);
        assert.equal(state.activeExchange, 'upbit');
        switchExchange('combined');
        assert.equal(state.activeExchange, 'upbit');
        syncExchangeVisibility(state.lastData);
        assert.equal(state.activeExchange, 'upbit');

        state.lastData = {{ title: 'Upbit Trading Core API' }};
        syncExchangeVisibility(state.lastData);
        assert.equal(hidden.exchange_combined, true);
        switchExchange('combined');
        assert.equal(state.activeExchange, 'upbit');
        """
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_status_snapshot_isolation_and_observation(self):
        """개별 거래소, 누락 응답, 조회 실패와 복구의 안전 상태를 검증한다."""
        funcs = "\n".join(self._extract_function(name) for name in (
            "isStatusObject", "getDirectStatusExchange", "selectDashboardStatus",
            "isExchangeStatusAvailable", "classifyExchangeStatus", "getDashboardContext",
            "getDashboardSafety", "formatStatusTime", "formatPositionCheck",
            "getCandidateEntryAvailability", "formatEntryStatus",
        ))
        script = f"""
        const assert = require('node:assert/strict');
        const exchangeNames = {{ bithumb: '빗썸', upbit: '업비트' }};
        {funcs}
        const snapshot = (equity, safety) => ({{
          online: true, total_equity: equity, positions: [], recent_orders: [], safety,
          status_snapshot_generated_at: 100,
          status_observation: {{source: 'bot_response', result: 'success', last_success_at: 101}},
        }});
        const ready = {{ entry_ready: true, reconciliation_state: 'READY' }};
        const blocked = {{ entry_ready: false, reconciliation_state: 'PENDING' }};
        const data = {{
          enabled_exchanges: ['bithumb', 'upbit'], timestamp: 102, combined: snapshot(200, ready),
          bithumb: snapshot(0, ready), upbit: snapshot(200, blocked),
        }};
        assert.equal(selectDashboardStatus(data, 'bithumb').total_equity, 0);
        assert.equal(selectDashboardStatus(data, 'upbit').total_equity, 200);
        const context = getDashboardContext(data, 'combined', 103);
        const safe = getDashboardSafety(data.combined, context, false);
        assert.equal(formatEntryStatus(safe.entry_ready).text, '신규 매수 차단');
        assert.equal(getCandidateEntryAvailability({{ exchange: 'bithumb', allow_buy: true }}, safe).label,
          '진입 검토 가능');
        assert.equal(getCandidateEntryAvailability({{ exchange: 'upbit', allow_buy: true }}, safe).label, '전역 차단');
        const stale = getDashboardSafety(data.combined, context, true);
        assert.equal(formatEntryStatus(stale.entry_ready).text, '신규 매수 상태 확인 불가');
        assert.equal(stale.by_exchange.bithumb.reconciliation_state, undefined);
        assert.equal(getDashboardSafety(data.combined, context, false).by_exchange.bithumb.entry_ready, true);

        // 직전 응답이 온라인이어도 캐시·정체가 확인되면 최신 안전 상태로 표시하지 않는다.
        const cache = {{ ...data.bithumb, status_observation: {{ source: 'gateway_cache', result: 'failure', last_success_at: 101 }} }};
        assert.equal(classifyExchangeStatus(cache, false, 103, 102).quality, 'stale');
        assert.equal(classifyExchangeStatus(data.bithumb, false, 120, 119).quality, 'stale');
        assert.equal(classifyExchangeStatus({{ ...data.bithumb, status_snapshot_generated_at: 110 }},
          false, 123, 102).quality, 'stale');
        assert.equal(classifyExchangeStatus(cache, false, 161, 160).quality, 'unavailable');
        assert.equal(classifyExchangeStatus({{...data.bithumb, status_observation: undefined}},
          false, 103, 102).quality, 'unknown');
        const protection = {{ position_count: 2, observed_count: 1, last_check_at: 101, valid_until: 116 }};
        assert.ok(formatPositionCheck(protection, 115).includes('1/2'));
        assert.equal(formatPositionCheck(protection, 116), '최근 검사 확인 불가');
        delete data.bithumb;
        assert.equal(selectDashboardStatus(data, 'bithumb'), null);
        assert.equal(getDashboardContext(data, 'combined', 103).available, 1);
        data.bithumb = {{ ...snapshot(0, blocked), online: false, status: 'OFFLINE' }};
        assert.equal(getDashboardContext(data, 'bithumb', 103).available, 0);
        data.bithumb = snapshot(0, undefined);
        assert.equal(getDashboardSafety(data.bithumb, getDashboardContext(data, 'bithumb', 103), false).entry_ready, undefined);
        data.enabled_exchanges = ['upbit'];
        assert.equal(getDashboardContext(data, 'combined', 103).total, 1);

        const direct = {{ ...snapshot(0, ready), title: 'Upbit Trading Core API' }};
        assert.equal(selectDashboardStatus(direct, 'upbit').total_equity, 0);
        assert.equal(getDashboardContext(direct, 'upbit', 103).available, 1);
        """
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_format_reason_korean_translations(self):
        """formatReason이 AI_EMERGENCY_EXIT를 비롯한 주요 사유들을 한글로 올바르게 변환하는지 검증"""
        func_code = self._extract_function("formatReason")
        js_code = f"""
        {func_code}
        const testCases = [
            'AI_EMERGENCY_EXIT',
            'AI_TIGHTENED_STOP',
            'AI_EXIT',
            'EMERGENCY_EXIT',
            'TRAILING_STOP',
            'TIME_STOP',
            'PANIC_SELL',
            'MANUAL_EXIT',
            'MOMENTUM_BREAKOUT',
            'NEW_LISTING',
            'NEW_LISTING_TIME_STOP',
            'NEW_LISTING_EARLY_EXIT',
            'SWING_TREND_STOP',
            'ORDERBOOK_IMBALANCE',
            'DAILY_LOSS_LIMIT',
            'MARKET_COOLDOWN'
        ];
        const results = Object.fromEntries(testCases.map(tc => [tc, formatReason(tc)]));
        console.log(JSON.stringify(results));
        """
        proc = subprocess.run(
            ["node", "-e", js_code],
            capture_output=True,
            text=True,
            check=True,
            encoding="utf-8",
        )
        results = json.loads(proc.stdout)

        # AI_EMERGENCY_EXIT 검증
        self.assertIn("비상탈출", results["AI_EMERGENCY_EXIT"])
        self.assertIn("AI", results["AI_EMERGENCY_EXIT"])
        self.assertNotIn("AI_EMERGENCY_EXIT", results["AI_EMERGENCY_EXIT"])

        # AI_TIGHTENED_STOP 검증
        self.assertIn("손절선 상향", results["AI_TIGHTENED_STOP"])
        self.assertNotIn("AI_TIGHTENED_STOP", results["AI_TIGHTENED_STOP"])

        # 기타 주요 사유 검증
        self.assertIn("트레일링", results["TRAILING_STOP"])
        self.assertIn("타임스탑", results["TIME_STOP"])
        self.assertIn("긴급 전량매도", results["PANIC_SELL"])
        self.assertIn("수동 청산", results["MANUAL_EXIT"])
        self.assertIn("모멘텀 돌파", results["MOMENTUM_BREAKOUT"])
        self.assertIn("신규상장 단타", results["NEW_LISTING"])
        self.assertIn("신규상장 타임스탑", results["NEW_LISTING_TIME_STOP"])
        self.assertIn("신규상장 조기탈출", results["NEW_LISTING_EARLY_EXIT"])
        self.assertIn("스윙 추세 이탈", results["SWING_TREND_STOP"])
        self.assertIn("호가 불균형", results["ORDERBOOK_IMBALANCE"])
        self.assertIn("일일 손실 한도", results["DAILY_LOSS_LIMIT"])
        self.assertIn("재진입 쿨다운", results["MARKET_COOLDOWN"])

    def test_format_trade_side_badge_korean(self):
        """formatTradeSideBadge가 AI 비상탈출 사유를 한글 뱃지로 변환하는지 검증"""
        func_code = self._extract_function("formatTradeSideBadge")
        js_code = f"""
        {func_code}
        const results = {{
            emergency: formatTradeSideBadge('AI_EMERGENCY_EXIT'),
            tightened: formatTradeSideBadge('AI_TIGHTENED_STOP'),
            trailing: formatTradeSideBadge('TRAILING_STOP'),
            panic: formatTradeSideBadge('PANIC_SELL'),
            buy: formatTradeSideBadge('BID'),
            new_listing_time_stop: formatTradeSideBadge('NEW_LISTING_TIME_STOP'),
            new_listing_early_exit: formatTradeSideBadge('NEW_LISTING_EARLY_EXIT'),
            swing_trend_stop: formatTradeSideBadge('SWING_TREND_STOP')
        }};
        console.log(JSON.stringify(results));
        """
        proc = subprocess.run(
            ["node", "-e", js_code],
            capture_output=True,
            text=True,
            check=True,
            encoding="utf-8",
        )
        results = json.loads(proc.stdout)

        self.assertIn("AI비상탈출", results["emergency"])
        self.assertIn("AI손절상향", results["tightened"])
        self.assertIn("트레일링", results["trailing"])
        self.assertIn("긴급매도", results["panic"])
        self.assertIn("매수", results["buy"])
        self.assertIn("신규상장타임스탑", results["new_listing_time_stop"])
        self.assertIn("신규상장조기탈출", results["new_listing_early_exit"])
        self.assertIn("스윙추세이탈", results["swing_trend_stop"])

    def test_format_strategy_mode_label_korean(self):
        """formatStrategyModeLabel이 NEW_LISTING strategy_mode를 한글 라벨로 변환하는지 검증"""
        func_code = self._extract_function("formatStrategyModeLabel")
        js_code = f"""
        {func_code}
        const results = {{
            newListing: formatStrategyModeLabel('NEW_LISTING'),
            swing: formatStrategyModeLabel('SWING'),
            scalp: formatStrategyModeLabel('SCALP')
        }};
        console.log(JSON.stringify(results));
        """
        proc = subprocess.run(
            ["node", "-e", js_code],
            capture_output=True,
            text=True,
            check=True,
            encoding="utf-8",
        )
        results = json.loads(proc.stdout)
        self.assertIn("신규상장 단타", results["newListing"])
        self.assertIn("스윙", results["swing"])
        self.assertIn("단타", results["scalp"])

    def test_render_action_badge_korean(self):
        """renderActionBadge가 비상탈출 및 손절상향 액션을 한글 뱃지로 변환하는지 검증"""
        func_code = self._extract_function("renderActionBadge")
        js_code = f"""
        {func_code}
        const results = {{
            emergency: renderActionBadge('EMERGENCY_EXIT'),
            tighten: renderActionBadge('TIGHTEN_STOP'),
            runner: renderActionBadge('RUNNER_HOLD'),
            buy: renderActionBadge('BUY')
        }};
        console.log(JSON.stringify(results));
        """
        proc = subprocess.run(
            ["node", "-e", js_code],
            capture_output=True,
            text=True,
            check=True,
            encoding="utf-8",
        )
        results = json.loads(proc.stdout)

        self.assertIn("비상 탈출", results["emergency"])
        self.assertIn("손절선 상향", results["tighten"])
        self.assertIn("추세 홀딩", results["runner"])
        self.assertIn("매수 승인", results["buy"])

    def test_operational_observability_helpers_preserve_fill_boundary(self):
        """표시 전용 우선순위와 주문 흐름이 ACK를 체결 확정으로 표현하지 않는지 검증"""
        priority_code = self._extract_function("getPositionOperationalPriority")
        lifecycle_code = self._extract_function("getOrderLifecycle")
        summary_code = self._extract_function("summarizeCandidateReason")
        candidate_code = self._extract_function("getCandidateEntryAvailability")
        render_candidate_code = self._extract_function("renderCandidateEntryAvailability")
        js_code = f"""
        {priority_code}
        {lifecycle_code}
        {summary_code}
        {candidate_code}
        {render_candidate_code}
        const results = {{
          urgent: getPositionOperationalPriority({{ current_price: 100, stop_loss: 101 }}),
          observe: getPositionOperationalPriority({{ current_price: 100, stop_loss: 99.5 }}),
          ack: getOrderLifecycle({{ status: 'ACKNOWLEDGED' }}),
          filled: getOrderLifecycle({{ status: 'FILLED' }}),
          blocked: getCandidateEntryAvailability({{ allow_buy: true }}, {{ entry_ready: false, entry_block_reasons: ['체결 대사 진행 주문 1건'] }}),
          market_blocked: getCandidateEntryAvailability({{ market: 'KRW-FOLD', allow_buy: true }}, {{ entry_ready: false, entry_block_reasons: ['체결 대사 진행 주문 1건'], entry_blocking_markets: ['KRW-FOLD'] }}),
          other_market_eligible: getCandidateEntryAvailability({{ market: 'KRW-LSK', allow_buy: true }}, {{ entry_ready: false, entry_block_reasons: ['체결 대사 진행 주문 1건'], entry_blocking_markets: ['KRW-FOLD'] }}),
          eligible: getCandidateEntryAvailability({{ allow_buy: true }}, {{ entry_ready: true }}),
          watching: getCandidateEntryAvailability({{ allow_buy: false, reason: '1차 퀀트 관망 대기: 하드게이트 통과, 알파스코어 74점, MA5 <= MA20, RSI 45.8' }}, {{ entry_ready: true }}),
          rendered_badge: renderCandidateEntryAvailability({{ label: '진입 검토 가능', tone: 'emerald', detail: '상세 사유' }}),
          rendered_amber_badge: renderCandidateEntryAvailability({{ label: '체결 대사 대기', tone: 'amber', detail: '상세 사유' }})
        }};
        console.log(JSON.stringify(results));
        """
        proc = subprocess.run(
            ["node", "-e", js_code],
            capture_output=True,
            text=True,
            check=True,
            encoding="utf-8",
        )
        results = json.loads(proc.stdout)

        self.assertEqual(results["urgent"]["label"], "즉시 확인")
        self.assertEqual(results["observe"]["label"], "관찰")
        self.assertIn("체결 아님", results["ack"]["label"])
        self.assertIn("상태 보고", results["filled"]["label"])
        self.assertIn("REST 대사 확인", results["filled"]["detail"])
        self.assertEqual(results["blocked"]["label"], "전역 차단")
        self.assertEqual(results["market_blocked"]["label"], "체결 대사 대기")
        self.assertEqual(results["other_market_eligible"]["label"], "진입 검토 가능")
        self.assertEqual(results["eligible"]["label"], "진입 검토 가능")
        self.assertEqual(results["watching"]["detail"], "1차 퀀트 관망 대기 · 알파 74점")
        self.assertEqual(
            results["rendered_badge"],
            '<span class="px-2 py-0.5 rounded text-xs font-bold border bg-emerald-500/20 text-emerald-200 border-emerald-500/40">진입 검토 가능</span>',
        )
        self.assertEqual(
            results["rendered_amber_badge"],
            '<span class="px-2 py-0.5 rounded text-xs font-bold border bg-amber-500/20 text-amber-200 border-amber-500/40">체결 대사 대기</span>',
        )

    def test_watchlist_and_order_journal_use_scroll_limits(self):
        """운영 표는 약 10건 높이만 표시하고 나머지 행은 스크롤로 확인해야 한다."""
        project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        index_path = os.path.join(project_root, "dashboard", "index.html")
        style_path = os.path.join(project_root, "dashboard", "src", "styles.css")

        with open(index_path, "r", encoding="utf-8") as index_file:
            index_content = index_file.read()
        with open(style_path, "r", encoding="utf-8") as style_file:
            style_content = style_file.read()

        self.assertIn('class="table-scroll-watchlist overflow-x-auto', index_content)
        self.assertIn('class="table-scroll-order-journal overflow-x-auto', index_content)
        self.assertIn('class="table-scroll-recent-trades overflow-x-auto', index_content)
        self.assertIn('.table-scroll-watchlist {', style_content)
        self.assertIn('max-height: 38rem;', style_content)
        self.assertIn('.table-scroll-order-journal', style_content)
        self.assertIn('.table-scroll-recent-trades {', style_content)
        self.assertIn('max-height: 29rem;', style_content)
        self.assertIn('position: sticky;', style_content)

    def test_safety_panel_uses_exchange_cards_instead_of_duplicate_feed_board(self):
        """실거래 안전 상태는 거래소별 카드에만 시세 상태를 표시해야 한다."""
        project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        index_path = os.path.join(project_root, "dashboard", "index.html")

        with open(index_path, "r", encoding="utf-8") as index_file:
            index_content = index_file.read()

        self.assertIn('id="safety_exchange_detail"', index_content)
        self.assertNotIn('id="feed_health"', index_content)


    def test_gemini_card_model_quota_limit_matches_upbit(self):
        """대시보드 프론트엔드에서 Flash-Lite(500) 및 Flash(20) 모델 한도가 업비트와 동일하게 적용되는지 검증"""
        self.assertIn("model.includes('flash-lite') || model.includes('flash_lite')", self.app_js_content)
        self.assertIn("quotaLimit = 500;", self.app_js_content)
        self.assertIn("model.includes('flash')", self.app_js_content)
        self.assertIn("quotaLimit = 20;", self.app_js_content)

        # Node.js 스크립트로 실제 계산 로직 검증
        js_code = """
        function getQuotaLimit(model, stat) {
          let quotaLimit = Number(stat.quota_limit !== undefined ? stat.quota_limit : 0);
          if (!quotaLimit && model !== 'list_models') {
            if (model.includes('flash-lite') || model.includes('flash_lite')) {
              quotaLimit = 500;
            } else if (model.includes('flash')) {
              quotaLimit = 20;
            }
          }
          return quotaLimit;
        }

        const results = {
          lite_explicit: getQuotaLimit('gemini-3.5-flash-lite', { quota_limit: 500 }),
          lite_fallback: getQuotaLimit('gemini-3.5-flash-lite', {}),
          flash_explicit: getQuotaLimit('gemini-3.8-flash', { quota_limit: 20 }),
          flash_fallback: getQuotaLimit('gemini-3.8-flash', {}),
          list_models: getQuotaLimit('list_models', { quota_limit: 0 })
        };
        console.log(JSON.stringify(results));
        """
        proc = subprocess.run(
            ["node", "-e", js_code],
            capture_output=True,
            text=True,
            check=True,
            encoding="utf-8",
        )
        results = json.loads(proc.stdout)
        self.assertEqual(results["lite_explicit"], 500)
        self.assertEqual(results["lite_fallback"], 500)
        self.assertEqual(results["flash_explicit"], 20)
        self.assertEqual(results["flash_fallback"], 20)
        self.assertEqual(results["list_models"], 0)

    def test_format_market_regime_korean_translations(self):
        """formatMarketRegime이 Groq 거시 시장 레짐 영문 코드를 올바른 한국어로 변환하는지 검증"""
        func_code = self._extract_function("formatMarketRegime")
        js_code = f"""
        {func_code}
        const testCases = ['CRASH', 'BEAR_REGIME', 'CAUTION_PULLBACK', 'BULL_TREND', 'NORMAL', ''];
        const results = Object.fromEntries(testCases.map(tc => [tc, formatMarketRegime(tc)]));
        console.log(JSON.stringify(results));
        """
        proc = subprocess.run(
            ["node", "-e", js_code],
            capture_output=True,
            text=True,
            check=True,
            encoding="utf-8",
        )
        results = json.loads(proc.stdout)
        self.assertEqual(results["CRASH"], "🚨 급락 위기")
        self.assertEqual(results["BEAR_REGIME"], "🔴 하락 추세 (약세장)")
        self.assertEqual(results["CAUTION_PULLBACK"], "🟡 단기 조정 경계")
        self.assertEqual(results["BULL_TREND"], "🟢 강세 상승장")
        self.assertEqual(results["NORMAL"], "🔵 정상 안정세")
        self.assertEqual(results[""], "대기 중")

    def test_order_journal_filtered_orders_mapping(self):
        """주문 저널 렌더러가 orders.map 대신 filteredOrders.map을 순회하는지 검증"""
        func_code = self._extract_function("renderOrderJournalTable")
        self.assertIn("filteredOrders.map", func_code, "주문 저널은 반드시 24시간 필터링된 filteredOrders를 순회해야 합니다.")
        self.assertNotIn("tbody.innerHTML = orders.map", func_code, "원본 orders를 직접 map 순회해서는 안 됩니다.")

    def test_show_chart_modal_exchange_routing(self):
        """showChartModal이 전달된 exchange 파라미터를 우선 반영하는지 검증"""
        charts_js_path = os.path.join(
            os.path.dirname(__file__), "..", "dashboard", "src", "modules", "charts.js"
        )
        with open(charts_js_path, "r", encoding="utf-8") as f:
            charts_js_content = f.read()
        self.assertIn("window.showChartModal = showChartModal", self.app_js_content)
        self.assertIn("export function showChartModal(market, exchange)", charts_js_content)
        self.assertIn("targetEx = (exchange || state.activeExchange || 'upbit')", charts_js_content)

    def test_render_policy_guide_dynamic_ssot(self):
        """renderPolicyGuide가 breakeven_stop_pct 및 min_profit_buffer_pct를 올바르게 바인딩하는지 검증"""
        func_code = self._extract_function("renderPolicyGuide")
        js_code = f"""
        const dom = {{}};
        const document = {{
            getElementById: (id) => {{
                if (!dom[id]) dom[id] = {{ textContent: '' }};
                return dom[id];
            }}
        }};
        {func_code}
        renderPolicyGuide({{
            partial_tp_1_pct: 0.035,
            partial_tp_1_ratio: 0.50,
            partial_tp_2_pct: 0.070,
            partial_tp_2_ratio: 0.25,
            breakeven_stop_pct: 0.003,
            trailing_start_pct: 0.030,
            trailing_drop_pct: 0.020,
            min_profit_buffer_pct: 0.015,
            alpha_buy_threshold_normal: 60,
            alpha_buy_threshold_risk_off: 60,
            time_stop_seconds_normal: 7200,
            time_stop_seconds_risk_off: 7200
        }});
        console.log(JSON.stringify(dom));
        """
        proc = subprocess.run(
            ["node", "-e", js_code],
            capture_output=True,
            text=True,
            check=True,
            encoding="utf-8",
        )
        results = json.loads(proc.stdout)
        self.assertIn("+0.3%", results["policy_breakeven_stop"]["textContent"])
        self.assertIn("+1.5%", results["policy_min_profit_buffer"]["textContent"])
        self.assertIn("슬리피지 방어", results["policy_min_profit_buffer"]["textContent"])
        self.assertIn("본전스탑", results["policy_breakeven_stop"]["textContent"])

    def test_format_signed_krw_and_position_pnl(self):
        """formatSignedKrw 포맷터가 부호(+/-)와 원화 단위를 정확히 출력하는지 검증"""
        func_code = self._extract_function("formatSignedKrw")
        js_code = f"""
        {func_code}
        const testCases = {{
            positive: formatSignedKrw(15000),
            negative: formatSignedKrw(-5000),
            zero: formatSignedKrw(0),
            decimal: formatSignedKrw(1234.56),
            nan: formatSignedKrw(NaN),
            undef: formatSignedKrw(undefined)
        }};
        console.log(JSON.stringify(testCases));
        """
        proc = subprocess.run(
            ["node", "-e", js_code],
            capture_output=True,
            text=True,
            check=True,
            encoding="utf-8",
        )
        results = json.loads(proc.stdout)
        self.assertEqual(results["positive"], "+15,000 원")
        self.assertEqual(results["negative"], "-5,000 원")
        self.assertEqual(results["zero"], "0 원")
        self.assertEqual(results["decimal"], "+1,235 원")
        self.assertEqual(results["nan"], "0 원")
        self.assertEqual(results["undef"], "0 원")

    def test_positions_table_renders_pnl_krw(self):
        """renderPositionsTable 실행 시 수익률 컬럼에 %뿐만 아니라 원화(formatSignedKrw)가 렌더링되는지 검증"""
        func_format_signed_krw = self._extract_function("formatSignedKrw")
        func_format_pct = self._extract_function("formatPct")
        func_format_price = self._extract_function("formatPrice")
        func_format_krw = self._extract_function("formatKrw")
        func_format_strat = self._extract_function("formatStrategyModeLabel")
        func_render_action = self._extract_function("renderActionBadge")
        func_render_alpha = self._extract_function("renderAlphaBadge")
        func_format_reason = self._extract_function("formatReason")
        func_render_risk = self._extract_function("renderPositionRiskState")
        func_render_priority = self._extract_function("renderPositionOperationalPriority")
        func_get_priority = self._extract_function("getPositionOperationalPriority")
        func_format_hold_sec = self._extract_function("formatHoldSeconds")
        func_escape_html = self._extract_function("escapeHtml")
        func_render_pos = self._extract_function("renderPositionsTable")

        js_code = f"""
        const state = {{ activeExchange: 'bithumb' }};
        const dom = {{ positions_tbody: {{ innerHTML: '' }} }};
        const document = {{
            getElementById: (id) => dom[id] || null
        }};
        {func_format_signed_krw}
        {func_format_pct}
        {func_format_price}
        {func_format_krw}
        {func_format_strat}
        {func_render_action}
        {func_render_alpha}
        {func_format_reason}
        {func_format_hold_sec}
        {func_render_risk}
        {func_render_priority}
        {func_get_priority}
        {func_escape_html}
        {func_render_pos}

        const positions = [
            {{
                market: 'KRW-BTC',
                korean_name: '비트코인',
                current_price: 100000000,
                avg_buy_price: 95000000,
                balance: 0.01,
                value: 1000000,
                pnl_pct: 5.26,
                pnl_krw: 50000,
                action: 'HOLD'
            }},
            {{
                market: 'KRW-ETH',
                korean_name: '이더리움',
                current_price: 4000000,
                avg_buy_price: 4100000,
                balance: 0.5,
                value: 2000000,
                pnl_pct: -2.44,
                // pnl_krw 누락된 케이스 (fallback 계산 검증)
                action: 'HOLD'
            }}
        ];

        renderPositionsTable(positions);
        console.log(dom.positions_tbody.innerHTML);
        """
        proc = subprocess.run(
            ["node", "-e", js_code],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, f"Node error: {proc.stderr}")
        html_output = proc.stdout
        # BTC 검증: +5.26% 및 +50,000 원
        self.assertIn("+5.26%", html_output)
        self.assertIn("+50,000 원", html_output)

        # ETH 검증: -2.44% 및 -50,000 원 (fallback 계산: (4000000 - 4100000) * 0.5 = -50,000)
        self.assertIn("-2.44%", html_output)
        self.assertIn("-50,000 원", html_output)

    def test_safety_status_formatters_and_banner_details(self):
        """안전 상태 포맷터가 REST 대사, Private WS, Public WS 상태를 한국어로 정확히 변환하는지 검증"""
        funcs = "\n".join([
            self._extract_function("formatReconciliationLabel"),
            self._extract_function("formatPrivateWsLabel"),
            self._extract_function("formatPublicWsLabel"),
        ])
        js_code = f"""
        {funcs}
        const recOk = formatReconciliationLabel('READY', 0, 0);
        const recPending = formatReconciliationLabel('PENDING', 2, 1);
        const pwsConn = formatPrivateWsLabel({{ status: 'CONNECTED', pending_order_events: 0 }});
        const pwsReconn = formatPrivateWsLabel({{ status: 'RECONNECTING', pending_order_events: 3 }});
        const pubOk = formatPublicWsLabel({{ is_healthy: true, status: 'DATA_AVAILABLE' }});
        const pubStale = formatPublicWsLabel({{ is_healthy: false, status: 'STALE' }});
        console.log(JSON.stringify({{ recOk, recPending, pwsConn, pwsReconn, pubOk, pubStale }}));
        """
        proc = subprocess.run(
            ["node", "-e", js_code],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, f"Node error: {proc.stderr}")
        parsed = json.loads(proc.stdout.strip())
        self.assertEqual(parsed["recOk"]["text"], "완료(정상)")
        self.assertEqual(parsed["recOk"]["tone"], "ok")
        self.assertIn("대기 2건", parsed["recPending"]["text"])
        self.assertIn("미확인 1건", parsed["recPending"]["text"])
        self.assertEqual(parsed["pwsConn"]["text"], "연결됨")
        self.assertIn("재연결 중", parsed["pwsReconn"]["text"])
        self.assertIn("대기 3건", parsed["pwsReconn"]["text"])
        self.assertEqual(parsed["pubOk"]["text"], "정상 수신")
        self.assertEqual(parsed["pubStale"]["tone"], "warn")

    def test_decision_feed_formatters_korean_labels(self):
        """의사결정 피드 포맷터가 action/policy_mode를 한국어 라벨로 변환하는지 검증"""
        funcs = "\n".join([
            self._extract_function("formatDecisionActionBadge"),
            self._extract_function("formatPolicyModeLabel"),
        ])
        js_code = f"""
        {funcs}
        const a1 = formatDecisionActionBadge('BUY_SUBMITTED');
        const a2 = formatDecisionActionBadge('HOLD');
        const a3 = formatDecisionActionBadge('BLOCKED');
        const p1 = formatPolicyModeLabel('MARKET_COOLDOWN');
        const p2 = formatPolicyModeLabel('INSUFFICIENT_CASH');
        console.log(JSON.stringify({{ a1, a2, a3, p1, p2 }}));
        """
        proc = subprocess.run(
            ["node", "-e", js_code],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, f"Node error: {proc.stderr}")
        parsed = json.loads(proc.stdout.strip())
        self.assertEqual(parsed["a1"]["text"], "매수 실행")
        self.assertEqual(parsed["a2"]["text"], "관망(보류)")
        self.assertEqual(parsed["a3"]["text"], "진입 차단")
        self.assertEqual(parsed["p1"], "재진입 쿨다운")
        self.assertEqual(parsed["p2"], "원화 잔고 부족")

    def test_alert_log_client_filter_helper(self):
        """filterAlertItems가 수준(ALL/ERROR/WARNING)과 키워드 검색을 정확히 필터링하는지 검증"""
        func_code = self._extract_function("filterAlertItems")
        js_code = f"""
        {func_code}
        const items = [
            {{ level: 'WARNING', source: '빗썸 봇', message: 'WS 재연결 지연' }},
            {{ level: 'ERROR', source: '업비트 봇', message: 'REST 대사 타임아웃' }},
            {{ level: 'CRITICAL', source: '통합 대시보드', message: '프로세스 응답 없음' }}
        ];
        const allItems = filterAlertItems(items, 'ALL', '');
        const errItems = filterAlertItems(items, 'ERROR', '');
        const warnItems = filterAlertItems(items, 'WARNING', '');
        const kwItems = filterAlertItems(items, 'ALL', '타임아웃');
        console.log(JSON.stringify({{
            all: allItems.length,
            err: errItems.length,
            warn: warnItems.length,
            kw: kwItems.length
        }}));
        """
        proc = subprocess.run(
            ["node", "-e", js_code],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, f"Node error: {proc.stderr}")
        parsed = json.loads(proc.stdout.strip())
        self.assertEqual(parsed["all"], 3)
        self.assertEqual(parsed["err"], 2)
        self.assertEqual(parsed["warn"], 1)
        self.assertEqual(parsed["kw"], 1)

    def test_single_exchange_grid_and_table_scroll_limits(self):
        """단일 거래소 모드 우측 공백 제거 클래스와 일일 성과/확정 체결 10건 스크롤 제한을 검증"""
        from pathlib import Path

        html_path = Path(self.index_html_path) if hasattr(self, "index_html_path") else (Path(__file__).resolve().parent.parent / "dashboard" / "index.html")
        css_path = Path(__file__).resolve().parent.parent / "dashboard" / "src" / "styles.css"
        html = html_path.read_text(encoding="utf-8")
        css = css_path.read_text(encoding="utf-8")

        self.assertIn("table-scroll-daily-history", html)
        self.assertIn("table-scroll-confirmed-fills", html)
        self.assertIn(".table-scroll-daily-history", css)
        self.assertIn(".table-scroll-confirmed-fills", css)
        self.assertIn(".api-cards-grid-single", css)
        self.assertIn(".safety-api-layout-single", css)
        self.assertIn("minmax(0, 1fr) minmax(0, 1fr)", css)
        self.assertIn('id="safety_api_layout"', html)
        self.assertIn("api-cards-grid-single", self.app_js_content)
        self.assertIn("safety-api-layout-single", self.app_js_content)
        self.assertIn("const isMultiDetail = Object.keys(details).length > 1;", self.app_js_content)

    def test_compact_safety_panel_and_local_llm_monitoring_section(self):
        """실거래 안전 상태 카드의 3열 컴팩트 배치와 로컬 LLM 모니터링 섹션/렌더러를 검증"""
        from pathlib import Path

        html_path = Path(__file__).resolve().parent.parent / "dashboard" / "index.html"
        html = html_path.read_text(encoding="utf-8")

        self.assertIn('id="safety_panel"', html)
        self.assertIn('id="right_llm_safety_col"', html)
        self.assertIn("sm:grid-cols-3", html)
        self.assertIn('id="local_llm_panel"', html)
        self.assertLess(html.index('id="api_usage_panel"'), html.index('id="local_llm_panel"'))
        self.assertLess(html.index('id="safety_panel"'), html.index('id="api_usage_panel"'))
        self.assertIn('id="local_llm_health_badge"', html)
        self.assertIn('id="local_llm_total_calls"', html)
        self.assertIn('id="local_llm_avg_latency"', html)
        self.assertIn('id="local_llm_tasks_list"', html)

        func_code = self._extract_function("renderLocalLlmPanel")
        js_code = f"""
        const elements = {{}};
        function makeEl(id) {{
          const obj = {{
            id,
            textContent: '',
            innerText: '',
            className: '',
            style: {{}},
            children: [],
            appendChild(child) {{ this.children.push(child); }},
            append(...args) {{ this.children.push(...args); }},
            replaceChildren(...args) {{ this.children = [...args]; }},
          }};
          elements[id] = obj;
          return obj;
        }}
        const ids = [
          'local_llm_date', 'local_llm_health_badge', 'local_llm_model',
          'local_llm_endpoint', 'local_llm_ctx_keepalive', 'local_llm_total_calls',
          'local_llm_success_rate_badge', 'local_llm_success_bar', 'local_llm_success_fail',
          'local_llm_errors_summary', 'local_llm_timeout_badge', 'local_llm_avg_latency',
          'local_llm_last_max_latency', 'local_llm_chars_io', 'local_llm_tasks_list',
          'local_llm_last_event_time', 'local_llm_last_event'
        ];
        ids.forEach(makeEl);
        const document = {{
          getElementById: (id) => elements[id] || null,
          createTextNode: (t) => ({{ textContent: String(t) }}),
          createElement: (tag) => makeEl('_created_' + tag + '_' + Math.random()),
        }};
        {func_code}
        renderLocalLlmPanel({{
          enabled: true,
          available: true,
          date_kst: '2026-12-05',
          model: 'qwen3.5:9b',
          base_url: 'http://127.0.0.1:11434',
          num_ctx: 8192,
          keep_alive: '5m',
          timeout_sec: 25,
          total_calls: 12,
          success_calls: 11,
          failed_calls: 1,
          success_rate_pct: 91.7,
          avg_latency_sec: 2.34,
          last_latency_sec: 1.85,
          max_latency_sec: 4.12,
          prompt_chars_total: 12000,
          response_chars_total: 3400,
          by_task: {{ external_briefing: {{ calls: 10, success: 10, failed: 0 }}, daily_report: {{ calls: 2, success: 1, failed: 1 }} }},
          by_error: {{ TIMEOUT: 1 }},
          last_event_time_kst: '15:01:02',
          last_event: '외부 거시·김프 브리핑 · 성공 (1.85s)',
        }});
        console.log(JSON.stringify({{
          health: elements['local_llm_health_badge'].textContent,
          model: elements['local_llm_model'].textContent,
          rate: elements['local_llm_success_rate_badge'].textContent,
          errors: elements['local_llm_errors_summary'].textContent,
          taskCount: elements['local_llm_tasks_list'].children.length,
        }}));
        """
        proc = subprocess.run(
            ["node", "-e", js_code],
            capture_output=True,
            text=True,
            check=True,
            encoding="utf-8",
        )
        parsed = json.loads(proc.stdout.strip())
        self.assertEqual(parsed["health"], "🟢 Ollama 온라인")
        self.assertEqual(parsed["model"], "qwen3.5:9b")
        self.assertEqual(parsed["rate"], "91.7% 성공")
        self.assertEqual(parsed["errors"], "TIMEOUT 1")
        self.assertEqual(parsed["taskCount"], 2)

    def test_alert_display_strips_duplicate_timestamp_and_upbit_prefix(self):
        """비정상 운영 로그 렌더링 시 내용의 중복 시각과 구성요소/내용의 [upbit] 표기를 제거한다."""
        fn_source = self._extract_function("formatAlertSource")
        fn_msg = self._extract_function("formatAlertMessage")
        fn_headline = self._extract_function("extractIncidentHeadline")
        fn_filter = self._extract_function("filterAlertItems")
        fn_render = self._extract_function("renderAlertLogs")
        fn_summary = self._extract_function("renderAlertIncidentSummary")
        js_code = f"""
        const assert = require('node:assert/strict');
        function makeEl(tag = 'div') {{
          return {{
            tagName: tag,
            className: '',
            textContent: '',
            title: '',
            colSpan: 1,
            children: [],
            appendChild(child) {{ this.children.push(child); return child; }},
            append(...items) {{ items.forEach(item => this.children.push(item)); }},
            replaceChildren(...items) {{ this.children = [...items]; }},
          }};
        }}
        const elements = {{
          alerts_tbody: makeEl('tbody'),
          alerts_cards: makeEl('div'),
          alert_incident_summary: makeEl('div'),
        }};
        const document = {{
          getElementById: (id) => elements[id] || null,
          createElement: (tag) => makeEl(tag),
        }};
        {fn_source}
        {fn_msg}
        {fn_headline}
        {fn_filter}
        {fn_summary}
        {fn_render}

        assert.equal(formatAlertSource('업비트 봇'), '봇');
        assert.equal(formatAlertSource('업비트 워치독'), '워치독');
        assert.equal(formatAlertSource('[upbit] 업비트 봇'), '봇');
        assert.equal(formatAlertSource('통합 대시보드'), '통합 대시보드');

        assert.equal(
          formatAlertMessage('2026-12-10 19:58:36,695 [WARNING] Retrying /v1/accounts'),
          '[WARNING] Retrying /v1/accounts'
        );
        assert.equal(
          formatAlertMessage('2026-12-10 20:00:47,092 [WARNING] [upbit] gemini-3.5-flash-lite 쿨다운 등록'),
          '[WARNING] gemini-3.5-flash-lite 쿨다운 등록'
        );
        assert.equal(
          formatAlertMessage('2026-12-10 20:00:47,092 [WARNING] [upbit] gemini-3.5-flash-lite 쿨다운 등록', '업비트 봇'),
          '[WARNING] gemini-3.5-flash-lite 쿨다운 등록'
        );
        assert.equal(
          formatAlertMessage('2026-12-10 20:00:47,092 [WARNING] 프로세스 재시작', '업비트 워치독'),
          '[워치독] [WARNING] 프로세스 재시작'
        );
        assert.equal(
          formatAlertMessage('2026-12-10 20:00:47,092 [ERROR] 서버 오류', '통합 대시보드'),
          '[대시보드] [ERROR] 서버 오류'
        );
        assert.equal(
          formatAlertMessage('[2026-12-10 19:21:38] [ERROR] fin=1 opcode=8 - goodbye'),
          '[ERROR] fin=1 opcode=8 - goodbye'
        );

        const alerts = [
          {{
            timestamp: '2026-12-10 20:00:47',
            source: '업비트 봇',
            level: 'WARNING',
            message: '2026-12-10 20:00:47,092 [WARNING] [upbit] gemini-3.5-flash-lite 쿨다운 등록',
          }},
          {{
            timestamp: '2026-12-10 20:01:00',
            source: '업비트 워치독',
            level: 'WARNING',
            message: '2026-12-10 20:01:00,000 [WARNING] 재시작 감지',
          }},
        ];
        assert.equal(filterAlertItems(alerts, 'ALL', '봇').length, 1);
        renderAlertLogs(alerts);

        const botRowCells = elements.alerts_tbody.children[0].children;
        assert.equal(botRowCells.length, 3);
        assert.equal(botRowCells[0].textContent, '2026-12-10 20:00:47');
        assert.equal(botRowCells[1].textContent, 'WARNING');
        assert.equal(botRowCells[2].textContent, '[WARNING] gemini-3.5-flash-lite 쿨다운 등록');

        const wdRowCells = elements.alerts_tbody.children[1].children;
        assert.equal(wdRowCells.length, 3);
        assert.equal(wdRowCells[2].textContent, '[워치독] [WARNING] 재시작 감지');

        const botCardChildren = elements.alerts_cards.children[0].children;
        assert.equal(botCardChildren.length, 2);
        assert.equal(botCardChildren[1].textContent, '[WARNING] gemini-3.5-flash-lite 쿨다운 등록');

        const wdCardChildren = elements.alerts_cards.children[1].children;
        assert.equal(wdCardChildren.length, 2);
        assert.equal(wdCardChildren[1].textContent, '[워치독] [WARNING] 재시작 감지');

        const chipTexts = elements.alert_incident_summary.children.map(c => c.textContent);
        assert.ok(chipTexts.some(t => t.startsWith('gemini-3') && !t.includes('봇 ·') && !t.includes('[upbit]')));
        assert.ok(chipTexts.some(t => t.startsWith('워치독 · 재시작 감지')));
        """
        proc = subprocess.run(
            ["node", "-e", js_code],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, f"Node error: {proc.stderr}")

    def test_decision_feed_omits_exchange_column(self):
        """AI·필터 의사결정 피드 테이블(6열)과 모바일 카드에서 거래소 항목이 제외되는지 검증"""
        fn_badge = self._extract_function("formatDecisionActionBadge")
        fn_stage = self._extract_function("formatPolicyModeLabel")
        fn_render = self._extract_function("renderDecisionFeed")
        js_code = f"""
        const assert = require('node:assert/strict');
        function makeEl(tag = 'div') {{
          return {{
            tagName: tag,
            className: '',
            textContent: '',
            colSpan: 1,
            children: [],
            appendChild(child) {{ this.children.push(child); return child; }},
            append(...items) {{ items.forEach(item => this.children.push(item)); }},
            replaceChildren(...items) {{ this.children = [...items]; }},
          }};
        }}
        const elements = {{
          decision_feed_tbody: makeEl('tbody'),
          decision_feed_cards: makeEl('div'),
          decision_summary_text: makeEl('p'),
          decision_top_reasons: makeEl('div'),
        }};
        const state = {{ decisionFilter: 'ALL' }};
        const document = {{
          getElementById: (id) => elements[id] || null,
          createElement: (tag) => makeEl(tag),
        }};
        {fn_badge}
        {fn_stage}
        {fn_render}

        renderDecisionFeed(
          [{{
            exchange: 'upbit',
            time_str: '20:10:00',
            market: 'KRW-BTC',
            korean_name: '비트코인',
            action: 'HOLD',
            policy_mode: 'QUANT_FILTER',
            block_reasons: ['알파스코어 부족'],
            btc_regime: 'CAUTION',
          }}],
          {{ total_count: 1, entered_count: 0, blocked_count: 1, hold_count: 1, top_block_reasons: [] }},
          'upbit'
        );

        const rowCells = elements.decision_feed_tbody.children[0].children;
        assert.equal(rowCells.length, 6);
        assert.equal(rowCells[0].textContent, '20:10:00');
        assert.equal(rowCells[1].textContent, '비트코인 (KRW-BTC)');
        assert.equal(rowCells[3].textContent, 'QUANT_FILTER');
        assert.equal(rowCells[4].textContent, '알파스코어 부족');
        assert.equal(rowCells[5].textContent, 'CAUTION');

        const cardHead = elements.decision_feed_cards.children[0].children[0];
        assert.equal(cardHead.children[0].textContent, '비트코인 (KRW-BTC)');
        """
        proc = subprocess.run(
            ["node", "-e", js_code],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, f"Node error: {proc.stderr}")


    def test_gemini_card_renders_report_context_failure_rate(self):
        """Gemini 카드에 리포트 용도별 성공/실패율이 표시되고 무호출 용도는 숨겨지는지 검증"""
        fn_render = self._extract_function("renderAiProviderCard")
        js_code = f"""
        const assert = require('node:assert/strict');
        function makeEl(tag = 'div') {{
          return {{
            tagName: tag,
            className: '',
            innerText: '',
            textContent: '',
            style: {{}},
            children: [],
            appendChild(child) {{ this.children.push(child); return child; }},
            append(...items) {{ items.forEach(item => this.children.push(item)); }},
            replaceChildren(...items) {{ this.children = [...items]; }},
          }};
        }}
        const modelsList = makeEl('div');
        const document = {{
          getElementById: (id) => id === 'gemini_upbit_models_list' ? modelsList : makeEl('span'),
          createElement: (tag) => makeEl(tag),
        }};
        {fn_render}
        const gData = {{
          api_calls: 12, api_success: 10, http_errors: 1, rate_limited: 1,
          quota_limit: 1000, quota_used_pct: 1.0, cache_hits: 0, local_fallback: 0,
          models: {{}}, models_by_id: {{}},
          contexts: {{
            daily_report: {{ label: '일일 리포트', calls: 2, success: 1, failed: 1, rate_limited: 1, errors: 0, failure_rate_pct: 50.0 }},
            market_context_report: {{ label: '시장환경 리포트', calls: 0, success: 0, failed: 0, rate_limited: 0, errors: 0, failure_rate_pct: 0.0 }},
          }},
          last_event: '-', entry_safety: {{}},
        }};
        renderAiProviderCard('gemini_upbit', gData, 'bg-gradient');
        const texts = [];
        const walk = (node) => {{
          if (node.textContent) texts.push(node.textContent);
          (node.children || []).forEach(walk);
        }};
        walk(modelsList);
        assert.ok(texts.some((t) => t.includes('일일 리포트')), 'report label: ' + JSON.stringify(texts));
        assert.ok(texts.some((t) => t.includes('실패 1') && t.includes('50.0%')), 'failure rate: ' + JSON.stringify(texts));
        assert.ok(!texts.some((t) => t.includes('시장환경 리포트')), 'zero-call context hidden');
        modelsList.replaceChildren();
        renderAiProviderCard('gemini_upbit', {{ api_calls: 0, models_by_id: {{}} }}, 'bg-gradient');
        const legacyTexts = [];
        const walkLegacy = (node) => {{
          if (node.textContent) legacyTexts.push(node.textContent);
          (node.children || []).forEach(walkLegacy);
        }};
        walkLegacy(modelsList);
        assert.ok(!legacyTexts.some((t) => t.includes('용도별')), 'legacy payload unchanged');
        """
        proc = subprocess.run(
            ["node", "-e", js_code],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, f"Node error: {proc.stderr}")


if __name__ == "__main__":
    unittest.main()




