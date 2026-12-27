import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

KST = timezone(timedelta(hours=9))


def get_kst_now() -> datetime:
    """Get current datetime in Korea Standard Time (UTC+9)."""
    return datetime.now(timezone.utc).astimezone(KST)


def is_night_session(dt: datetime | None = None) -> bool:
    """Check if current or provided time is within KST Night Session (00:00 ~ 07:00)."""
    if dt is None:
        kst_dt = get_kst_now()
    else:
        if getattr(dt, "tzinfo", None) is not None:
            kst_dt = dt.astimezone(KST)
        else:
            kst_dt = dt
    return StrategyPolicy.NIGHT_SESSION_START_HOUR <= kst_dt.hour < StrategyPolicy.NIGHT_SESSION_END_HOUR


def is_us_volatility_session(dt: datetime | None = None) -> bool:
    """KST 기준 미국장 변동성 구간(18:00 ~ 05:59) 여부를 판별한다."""
    if dt is None:
        kst_dt = get_kst_now()
    else:
        if getattr(dt, "tzinfo", None) is not None:
            kst_dt = dt.astimezone(KST)
        else:
            kst_dt = dt
    return kst_dt.hour >= 18 or kst_dt.hour < 6


def is_weekend_session(dt: datetime | None = None) -> bool:
    """KST 기준 주말 저유동성 세션 (금요일 23:00 ~ 일요일 23:59:59) 판별."""
    if dt is None:
        kst_dt = get_kst_now()
    else:
        if getattr(dt, "tzinfo", None) is not None:
            kst_dt = dt.astimezone(KST)
        else:
            kst_dt = dt
    # weekday(): 월=0, 화=1, 수=2, 목=3, 금=4, 토=5, 일=6
    weekday = kst_dt.weekday()
    hour = kst_dt.hour
    if weekday == 4 and hour >= 23:  # 금요일 23시 이후
        return True
    if weekday in (5, 6):  # 토요일, 일요일 전일
        return True
    return False


class StrategyPolicy:
    """
    실거래 및 백테스트 공통 전략 파라미터 및 단일 실행 정책 (Single Source of Truth, SSOT)
    - 진입 목표가, 손절가, 부분익절, 트레일링, 타임스탑, 쿨다운, 알파 하드게이트 일원화
    """
    # 1. 목표가 / 손절가 / 손익비 (ATR 기반 동적 산출)
    ATR_TARGET_MULTIPLIER: float = 2.4   # ATR 기반 목표가 배수 (상향)
    ATR_STOP_MULTIPLIER: float = 1.4     # ATR 기반 손절가 배수 (타이트화)
    MIN_TARGET_PCT: float = 0.040        # 최소 목표 수익률 +4.0%
    PROFIT_TARGET_PCT: float = 0.040     # 기본 목표 수익률 호환 별칭 (+4.0%)
    MIN_STOP_PCT: float = 0.015          # 기본 최소 손절선 -1.5%
    STOP_LOSS_PCT: float = 0.018         # 기본 손절 -1.8% (눌림목 바닥 진입으로 손실폭 제한)
    PULLBACK_MIN_DISTANCE_BELOW_HIGH: float = 0.003 # 전고점 대비 최소 눌림 마진 0.3% (과도한 진입 차단 완화)

    # 1-0. 주말 저유동성 세션 전용 파라미터 (Adaptive Weekend Regime)
    WEEKEND_MOMENTUM_ALPHA_THRESHOLD: int = 78       # 주말 저유동성 모멘텀 돌파 알파 (78점 상향)
    WEEKEND_VOLUME_RATIO_MIN: float = 1.5           # 주말 수급 검증 최소 거래량 배수 (1.5배)
    WEEKEND_MAX_POS_PCT: float = 0.10               # 주말 최대 진입 비중 10% 캡

    # 1-1. 메이저 코인(BTC/ETH/SOL) 전용 목표가/익절/타임스탑 (낮은 변동성 적응 및 자금 잠김 방어)
    MAJOR_MIN_TARGET_PCT: float = 0.015          # 메이저 최소 목표 수익률 +1.5%
    MAJOR_MIN_STOP_PCT: float = 0.012            # 메이저 기본 최소 손절선 -1.2%
    MAJOR_PARTIAL_TP_1_PCT: float = 0.018        # 메이저 1차 분할 익절 +1.8% (도달 시 30% 익절)
    MAJOR_PARTIAL_TP_2_PCT: float = 0.035        # 메이저 2차 분할 익절 +3.5% (도달 시 30% 추가익절)
    MAJOR_TRAILING_START_PCT: float = 0.015      # 메이저 +1.5% 트레일링 스탑 활성화
    MAJOR_TRAILING_DROP_PCT: float = 0.010       # 메이저 최고점 대비 1.0% 하락 시 시장가 청산
    MAJOR_TIME_STOP_SECONDS_NORMAL: int = 7200   # 메이저 정상장 120분 타임스탑
    MAJOR_TIME_STOP_SECONDS_RISK_OFF: int = 3600 # 메이저 약세장 60분 타임스탑

    # 1-2. 대세 상승장(BULL_TREND) 전용 파라미터 (추세추종 러너 극대화)
    BULL_STOP_LOSS_PCT: float = 0.035            # 상승장 손절 -3.5% (알트 휩소 노이즈 방어 및 반등 여유 확보)
    BULL_PARTIAL_TP_1_PCT: float = 0.080         # 상승장 1차 분할 익절 +8.0% (수익 일부 확정 후 러너 유지)
    BULL_PARTIAL_TP_2_PCT: float = 0.200         # 상승장 2차 분할 익절 +20.0% (대세 급등 추세 수익 극대화)
    BULL_TRAILING_START_PCT: float = 0.070       # +7.0% 도달 시 트레일링 스탑 개시
    BULL_TRAILING_DROP_PCT: float = 0.050        # 최고점 대비 5.0% 하락 시 청산 (급등 중 눌림목 버퍼 확대)
    BULL_TIME_STOP_SECONDS: int = 21600          # 상승장 360분 (6시간) 타임스탑 (추세 랠리 충분한 대기)
    BULL_TIME_STOP_MAX_HOLD_SECONDS: int = 28800 # 지지선 유지 시 최대 480분 (8시간) 홀딩 유예
    ALPHA_BUY_THRESHOLD_BULL: int = 72           # 상승장 알파 승인 점수 (잡매매 방지 72점 대폭 상향)
    ALPHA_BUY_THRESHOLD_NIGHT_BULL: int = 75     # 상승장 심야 알파 승인 점수 (75점 상향)
    MOMENTUM_BREAKOUT_ALPHA_THRESHOLD_BULL: int = 75       # 상승장 모멘텀 돌파 알파 (75점 대폭 상향)
    MOMENTUM_BREAKOUT_ALPHA_THRESHOLD_NIGHT_BULL: int = 78 # 상승장 심야 모멘텀 돌파 알파 (78점 상향)

    # 1-3. 중기/추세추종 스윙(SWING) 전용 파라미터 (Dual-Track)
    SWING_STOP_LOSS_PCT: float = 0.055           # 스윙 기본 손절 -5.5% (잔파동 노이즈 방어)
    SWING_HARD_STOP_PCT: float = 0.080           # 스윙 절대 하드스탑 -8.0% (비상 탈출)
    SWING_PARTIAL_TP_1_PCT: float = 0.080        # 스윙 1차 익절 +8.0% (수량 40% 실현)
    SWING_PARTIAL_TP_1_RATIO: float = 0.40       # 스윙 1차 익절 비중 40%
    SWING_PARTIAL_TP_2_PCT: float = 0.150        # 스윙 2차 익절 +15.0% (수량 30% 실현)
    SWING_PARTIAL_TP_2_RATIO: float = 0.30       # 스윙 2차 익절 비중 30%
    SWING_TRAILING_START_PCT: float = 0.080      # +8.0% 도달 시 트레일링 스탑 활성화
    SWING_TRAILING_DROP_PCT: float = 0.040       # 최고점 대비 4.0% 하락 시 시장가 청산 (눌림목 허용)
    SWING_BREAKEVEN_STOP_PCT: float = 0.015      # 1차 익절 완료 후 본전 보장 스탑 (+1.5% 안전 마진)
    SWING_TARGET_PCT: float = 0.150              # 스윙 기본 목표 수익률 +15.0%
    SWING_ALLOC_RATIO: float = 0.50              # 스윙 포지션 기본 배분 비중
    SWING_TIME_STOP_ENABLED: bool = False        # 스윙은 시간 기반 타임스탑 미적용 (추세 기반 청산)
    SWING_4H_DATA_UNAVAILABLE_MAX_HOLD_SECONDS: int = 43200  # 4H 확정봉 장애를 연속 관측한 뒤 보호 청산까지의 12시간
    SWING_ENTRY_EMA20_BUFFER_RATIO: float = 1.005            # 스윙 진입 시 4H EMA20 상단 지지 최소 비율 (1.005 = EMA20 +0.5% 이상 지지)
    SWING_MAX_4H_EMA20_DISPARITY: float = 1.15             # 스윙 진입 시 4H EMA20 대비 과열 이격 상한 (+15% 초과 추격 차단)
    SWING_MAX_CHANGE_RATE: float = 0.15                    # 스윙 스크리너 당일 등락률 과열 상한 (+15% 초과 상투 차단)
    SWING_TREND_EXIT_BUFFER_RATIO: float = 0.985             # 스윙 추세 이탈 청산 비율 (4H EMA20의 98.5% 미달 시 청산)

    # 1-3-1. 메이저 코인(BTC/ETH/SOL) 스윙 전용 파라미터 (낮은 변동성 적응 및 선제 수익 보존)
    SWING_MAJOR_PARTIAL_TP_1_PCT: float = 0.025          # 메이저 스윙 1차 익절 +2.5% (수량 40% 실현)
    SWING_MAJOR_PARTIAL_TP_1_RATIO: float = 0.40         # 메이저 스윙 1차 익절 비중 40%
    SWING_MAJOR_PARTIAL_TP_2_PCT: float = 0.050          # 메이저 스윙 2차 익절 +5.0% (수량 30% 실현)
    SWING_MAJOR_PARTIAL_TP_2_RATIO: float = 0.30         # 메이저 스윙 2차 익절 비중 30%
    SWING_MAJOR_TRAILING_START_PCT: float = 0.025        # +2.5% 도달 시 트레일링 스탑 활성화
    SWING_MAJOR_TRAILING_DROP_PCT: float = 0.012         # 최고점 대비 1.2% 하락 시 시장가 청산
    SWING_MAJOR_BREAKEVEN_STOP_PCT: float = 0.005        # 메이저 본전 보장 스탑 (+0.5% 안전 마진)
    SWING_MAJOR_AUTO_BREAKEVEN_TRIGGER_PCT: float = 0.018  # 메이저 스윙 자동 본전 발동 고점 (+1.8%)

    # 1-3-2. 전 전략 공통 및 알트 스윙 자동 본전 보장(Auto Break-Even)·실시간 급락 기준
    AUTO_BREAKEVEN_TRIGGER_PCT: float = 0.030            # 단타 고점 수익률 +3.0% 도달 시 자동 본전 보장 스탑 활성화
    AUTO_BREAKEVEN_STOP_PCT: float = 0.003               # 자동 본전 스탑 최소 보장 마진 (+0.3%, 수수료 커버)
    SWING_ALT_AUTO_BREAKEVEN_TRIGGER_PCT: float = 0.050  # 알트 스윙 자동 본전 발동 고점 (+5.0%, +3.0% 조기 털림 방지)
    SWING_ALT_AUTO_BREAKEVEN_STOP_PCT: float = 0.005     # 알트 스윙 1차 익절 전 자동 본전 마진 (+0.5%, 1차 익절 후 +1.5% 상향)
    SWING_SEVERE_DROP_PCT: float = 0.070                 # 스윙 실시간 휩소 완충 우회 급락 임계치 (-7.0%, 기본 손절 -5.5%와 하드스탑 -8.0% 사이)
    # 1-3-3. 지정가 미체결 재정정·스마트오더 허용 계획가 버퍼 & 분할익절 지정가 TTL
    LIMIT_ORDER_CHASE_BUFFER_PCT: float = 0.0015         # 스윙/고확신 추격 버퍼 기본 비율 (+0.15%)
    LIMIT_ORDER_CHASE_MIN_TICKS: int = 1                 # 1호가 비율이 0.15% 초과인 종목의 최소 추격 허용 틱 수
    LIMIT_ORDER_CHASE_MAX_PCT: float = 0.0035            # 틱 버퍼 적용 시에도 절대 초과 금지 상한 (+0.35%)
    PARTIAL_TP_LIMIT_TTL_SEC: int = 30                   # 수익권 1차/2차 분할익절 Ask1 지정가 TTL(초) — 만료 시 시장가 폴백

    # 1-3-3-1. Phase 2 스윙 전용 MTF 알파 & 4H ATR 동적 손절·R-배수 익절·리스크 패리티 정책
    SWING_MTF_ALPHA_ENABLED: bool = True                 # 스윙 전용 멀티타임프레임 알파 스코어 활성 (env 롤백 가능)
    SWING_DYNAMIC_RISK_ENABLED: bool = True              # 4H ATR 기반 동적 손절·R-배수 익절·트레일링 활성 (env 롤백 가능)
    SWING_MTF_MIN_ALPHA_SCORE: int = 60                  # 스윙 MTF 알파 최소 승인 점수 (NORMAL/BULL_TREND)
    SWING_MTF_MIN_ALPHA_SCORE_RISK_OFF: int = 65         # 스윙 MTF 알파 최소 승인 점수 (RISK_OFF)
    SWING_ATR_SL_MULTIPLIER: float = 2.0                 # 4H Wilder ATR 동적 손절 승수 (stop_dist = 2.0 * ATR_4H%)
    SWING_MAJOR_MIN_SL_PCT: float = 0.020                # 메이저 스윙 최소 동적 손절폭 (-2.0%)
    SWING_MAJOR_MAX_SL_PCT: float = 0.035                # 메이저 스윙 최대 동적 손절폭 (-3.5%)
    SWING_ALT_MIN_SL_PCT: float = 0.035                  # 알트 스윙 최소 동적 손절폭 (-3.5%)
    SWING_ALT_MAX_SL_PCT: float = 0.065                  # 알트 스윙 최대 동적 손절폭 (-6.5%)
    SWING_BREAKEVEN_R_MULTIPLE: float = 1.5              # 자동 본전 스탑 발동 R-배수 (+1.5R)
    SWING_TP1_R_MULTIPLE: float = 2.0                    # 1차 분할익절(40%) R-배수 (+2.0R)
    SWING_TP2_R_MULTIPLE: float = 3.5                    # 2차 분할익절(30%) R-배수 (+3.5R)
    SWING_TRAIL_START_R_MULTIPLE: float = 2.0            # 샹들리에 트레일링 개시 R-배수 (+2.0R)
    SWING_TRAIL_ATR_MULTIPLIER: float = 2.0              # 4H ATR 샹들리에 트레일링 드롭 승수
    SWING_MAJOR_TRAIL_MIN_DROP_PCT: float = 0.015        # 메이저 4H ATR 트레일링 최소 드롭폭 (1.5%)
    SWING_MAJOR_TRAIL_MAX_DROP_PCT: float = 0.030        # 메이저 4H ATR 트레일링 최대 드롭폭 (3.0%)
    SWING_ALT_TRAIL_MIN_DROP_PCT: float = 0.025          # 알트 4H ATR 트레일링 최소 드롭폭 (2.5%)
    SWING_ALT_TRAIL_MAX_DROP_PCT: float = 0.055          # 알트 4H ATR 트레일링 최대 드롭폭 (5.5%)
    SWING_MAJOR_MAX_SINGLE_POS_PCT: float = 0.35         # 스윙 리스크 패리티 단일 종목 상한 (메이저 35%)
    SWING_ALT_MAX_SINGLE_POS_PCT: float = 0.30           # 스윙 리스크 패리티 단일 종목 상한 (알트 30%)

    # 1-3-3-2. Phase 2-3 시장 폭(Breadth)·레짐 히스테리시스·72H BTC 베타 캡·18~05h 적응형 필터
    MARKET_BREADTH_ENABLED: bool = True                  # 업비트 전체 KRW 시장 폭 레짐 보조 판정 활성
    REGIME_HYSTERESIS_ENABLED: bool = True               # 비긴급 단기 레짐 전환 연속 N회 확인 히스테리시스 활성
    REGIME_HYSTERESIS_CONFIRM_COUNT: int = 2             # 비긴급 레짐 전환 확정 연속 횟수
    PORTFOLIO_BETA_CAP_ENABLED: bool = True              # 포트폴리오 72H 유효 BTC 베타 상한 캡 활성
    PORTFOLIO_MAX_BTC_BETA: float = 1.35                 # 포트폴리오 유효 BTC 베타 상한 (1.35x)
    PORTFOLIO_DEFAULT_BETA_MAJOR: float = 1.0            # 표본 부족 시 메이저 기본 베타
    PORTFOLIO_DEFAULT_BETA_ALT: float = 1.25             # 표본 부족 시 알트 보수적 기본 베타
    PORTFOLIO_BETA_MIN: float = 0.3                      # 개별 종목 베타 하한 클램프
    PORTFOLIO_BETA_MAX: float = 2.5                      # 개별 종목 베타 상한 클램프
    SWING_ADAPTIVE_SESSION_FILTER_ENABLED: bool = True   # 스윙 18~05h 돌파 추격 허들 상향 / 눌림 지지 정상 허용
    SWING_US_SESSION_CHASE_ALPHA_PENALTY: int = 8        # 18~05h 돌파/확장 추격 시 알파 허들 가산점
    SWING_US_SESSION_CHASE_ALLOC_RATIO: float = 0.70     # 18~05h 돌파/확장 추격 시 비중 축소 계수
    SWING_PULLBACK_SUPPORT_MAX_ATR_DIST: float = 1.2     # 눌림목 지지 판별 최대 1H ATR 정규화 이격도
    SWING_PULLBACK_SUPPORT_MAX_PCT_B: float = 0.65       # 눌림목 지지 판별 최대 5m %B
    SWING_PULLBACK_SUPPORT_MIN_DROP_FROM_HIGH: float = 0.005  # 눌림목 지지 판별 직전 12봉 고점 대비 최소 눌림(0.5%)

    # 1-3-4. BTC 1D EMA60 거시 레짐 스위치 및 1H 과매도 평균회귀(MEAN_REVERSION) 정책
    MACRO_REGIME_SWITCH_ENABLED: bool = True             # BTC 1D EMA60 거시 레짐 스위치 (하락장 추세 스윙 차단)
    MACRO_BTC_EMA_PERIOD: int = 60                       # 거시 추세 판정 일봉 확정 EMA 기간 (3.8년 연도별 검증 기반)
    MACRO_BTC_BULL_BUFFER_RATIO: float = 1.000           # 상승/회복장 판정 EMA 대비 버퍼 비율
    MACRO_REGIME_BEAR_BLOCK_SWING: bool = True           # MACRO_BEAR/UNKNOWN 시 신규 추세 스윙 진입 차단
    # 관찰 전용 MACRO_RECOVERY (실거래 allow_trend_swing 계약 무변경)
    MACRO_RECOVERY_SHADOW_ENABLED: bool = True           # 하락장 내 반등 구간 스윙 후보 SHADOW_RECOVERY_SWING 기록
    MACRO_RECOVERY_EMA_PERIOD: int = 20                  # 회복 관찰 판정 BTC 1D 확정 EMA 기간
    MACRO_RECOVERY_MIN_BTC_7D_PCT: float = 0.0           # 회복 관찰 최소 BTC 7일 변화율 (> 0.0%)
    MACRO_RECOVERY_REQUIRE_SLOPE_UP: bool = True         # 회복 관찰 1D EMA20 전일 대비 기울기 양수 필수
    MACRO_RECOVERY_OBSERVE_MARKETS: tuple[str, ...] = ("KRW-BTC", "KRW-ETH", "KRW-SOL")  # 관찰 전용 유입 메이저
    # 관찰 전용 MACRO_BEAR 알트 RS 주도주 (실거래 allow_trend_swing 계약 무변경, 기본 비활성 opt-in)
    MACRO_BEAR_RS_ALT_SHADOW_ENABLED: bool = False       # 하락장 알트 RS 주도주 SHADOW_BEAR_RS_ALT 기록 (기본 False)
    MACRO_BEAR_RS_ALT_MIN_RS_PCT: float = 2.0            # 최소 BTC 대비 당일 상대강도 (+2.0%, RS_LEADER_MIN_RS 정합)
    MACRO_BEAR_RS_ALT_MIN_CHANGE_RATE: float = 0.005     # 최소 당일 상승률 (+0.5%, 단순 덜 하락 종목 배제)
    MACRO_BEAR_RS_ALT_MAX_CHANGE_RATE: float = 0.150     # 최대 당일 상승률 (+15.0%, 급등 상투 제외)
    MACRO_BEAR_RS_ALT_MIN_TRADE_VALUE_KRW: float = 10_000_000_000.0  # 최소 24시간 거래대금 (100억 원)
    MACRO_BEAR_RS_ALT_TOP_COUNT: int = 3                 # 사이클당 관찰 전용 유입 최대 알트 종목 수
    MACRO_BEAR_RS_ALT_REQUIRE_4H_TREND: bool = True      # 4H 추세 정배열(evaluate_swing_trend_entry) 통과 시에만 기록
    MR_ENABLED: bool = True                              # 하락장 1H 과매도 평균회귀 신호 평가·감사 기록 활성
    MR_ENFORCEMENT_ENABLED: bool = False                 # 기본 관찰/Shadow 모드 (실주문은 거래소별 env로 명시 승인)
    MR_RSI_MAX: float = 25.0                             # 1H 확정봉 Wilder RSI(14) 과매도 상한
    MR_BB_Z_MAX: float = -2.0                            # 1H 확정봉 20봉 볼린저 z-score 상한 (상위 30개·200일 검증 반영)
    MR_BTC_7D_MAX_ABS_CHANGE_PCT: float = 0.08           # 평균회귀 횡보장 필터 (|BTC 7일 변동률| <= 8.0%)
    MR_REQUIRE_BULL_CANDLE: bool = True                  # 직전 1H 확정봉 양봉 반등 확인 필수
    MR_ATR_SL_MULTIPLIER: float = 2.0                    # 1H Wilder ATR 손절 배수
    MR_MIN_SL_PCT: float = 0.015                         # 평균회귀 최소 손절폭 (-1.5%)
    MR_MAX_SL_PCT: float = 0.060                         # 평균회귀 최대 손절폭 (-6.0%)
    MR_HARD_STOP_PCT: float = 0.065                      # 평균회귀 비상 하드스탑 (-6.5%)
    MR_TP_R_MULTIPLE: float = 1.5                        # 목표 수익 R-배수 (OOS PF 안정 기준 1.5R)
    MR_MAX_HOLD_SECONDS: int = 108000                    # 최대 보유 타임스탑 (30시간)
    MR_MAX_ALLOC_PCT: float = 0.10                       # 소액 실주문 시 단일 종목 최대 비중 (10%)
    MR_MAX_OPEN_POSITIONS: int = 2                       # 평균회귀 동시 보유 최대 종목 수
    MR_COOLDOWN_SL_SEC: float = 43200.0                  # 평균회귀 손절 후 쿨다운 (12시간)
    MR_COOLDOWN_TP_SEC: float = 21600.0                  # 평균회귀 익절 후 쿨다운 (6시간)
    MR_ALLOW_MAJORS: bool = True                         # 메이저(BTC/ETH/SOL) 포함 허용

    @classmethod
    def _get_bool_env_flag(cls, setting: str, default: bool, exchange: str | None = None) -> bool:
        """거래소별 우선 환경변수 불리언 플래그를 공통 해석한다."""
        env_val = cls._get_new_listing_env_value(setting, exchange)
        if env_val in ("true", "1", "yes", "y", "on", "enable", "enabled"):
            return True
        if env_val in ("false", "0", "no", "n", "off", "disable", "disabled"):
            return False
        return default

    @classmethod
    def is_macro_regime_switch_enabled(cls, exchange: str | None = None) -> bool:
        """BTC 1D 거시 레짐 스위치 활성화 여부."""
        return cls._get_bool_env_flag("MACRO_REGIME_SWITCH_ENABLED", cls.MACRO_REGIME_SWITCH_ENABLED, exchange)

    @classmethod
    def is_macro_recovery_shadow_enabled(cls, exchange: str | None = None) -> bool:
        """MACRO_RECOVERY 구간 스윙 후보 관찰(Shadow) 기록 활성화 여부 (실거래 영향 없음)."""
        return cls._get_bool_env_flag(
            "MACRO_RECOVERY_SHADOW_ENABLED",
            cls.MACRO_RECOVERY_SHADOW_ENABLED,
            exchange,
        )

    @classmethod
    def is_macro_bear_rs_alt_shadow_enabled(cls, exchange: str | None = None) -> bool:
        """MACRO_BEAR 구간 알트 RS 주도주 관찰(Shadow) 기록 활성화 여부 (기본 False, 실거래 무영향)."""
        return cls._get_bool_env_flag(
            "MACRO_BEAR_RS_ALT_SHADOW_ENABLED",
            cls.MACRO_BEAR_RS_ALT_SHADOW_ENABLED,
            exchange,
        )

    @classmethod
    def is_mr_enabled(cls, exchange: str | None = None) -> bool:
        """1H 과매도 평균회귀 신호 평가 및 감사 기록 활성화 여부."""
        return cls._get_bool_env_flag("MR_ENABLED", cls.MR_ENABLED, exchange)

    @classmethod
    def is_mr_enforcement_enabled(cls, exchange: str | None = None) -> bool:
        """1H 과매도 평균회귀 소액 실주문 허용 여부(기본 False: 관찰/Shadow)."""
        return cls._get_bool_env_flag("MR_ENFORCEMENT_ENABLED", cls.MR_ENFORCEMENT_ENABLED, exchange)

    @classmethod
    def is_swing_mtf_alpha_enabled(cls, exchange: str | None = None) -> bool:
        """스윙 전용 멀티타임프레임 알파 스코어 활성화 여부 (env 즉시 롤백 지원)."""
        return cls._get_bool_env_flag("SWING_MTF_ALPHA_ENABLED", cls.SWING_MTF_ALPHA_ENABLED, exchange)

    @classmethod
    def is_swing_dynamic_risk_enabled(cls, exchange: str | None = None) -> bool:
        """4H ATR 동적 손절·R-배수 익절·트레일링 활성화 여부 (env 즉시 롤백 지원)."""
        return cls._get_bool_env_flag("SWING_DYNAMIC_RISK_ENABLED", cls.SWING_DYNAMIC_RISK_ENABLED, exchange)

    @classmethod
    def is_market_breadth_enabled(cls, exchange: str | None = None) -> bool:
        """업비트 시장 폭(Market Breadth) 레짐 보조 판정 활성화 여부."""
        return cls._get_bool_env_flag("MARKET_BREADTH_ENABLED", cls.MARKET_BREADTH_ENABLED, exchange)

    @classmethod
    def is_regime_hysteresis_enabled(cls, exchange: str | None = None) -> bool:
        """비긴급 단기 레짐 연속 2봉 히스테리시스 활성화 여부."""
        return cls._get_bool_env_flag("REGIME_HYSTERESIS_ENABLED", cls.REGIME_HYSTERESIS_ENABLED, exchange)

    @classmethod
    def is_portfolio_beta_cap_enabled(cls, exchange: str | None = None) -> bool:
        """포트폴리오 72H 유효 BTC 베타 캡 활성화 여부."""
        return cls._get_bool_env_flag("PORTFOLIO_BETA_CAP_ENABLED", cls.PORTFOLIO_BETA_CAP_ENABLED, exchange)

    @classmethod
    def is_swing_adaptive_session_filter_enabled(cls, exchange: str | None = None) -> bool:
        """스윙 18~05h 미국장 시간대별 적응형 필터 활성화 여부."""
        return cls._get_bool_env_flag(
            "SWING_ADAPTIVE_SESSION_FILTER_ENABLED",
            cls.SWING_ADAPTIVE_SESSION_FILTER_ENABLED,
            exchange,
        )

    @classmethod
    def get_portfolio_max_btc_beta(cls) -> float:
        """포트폴리오 유효 BTC 베타 상한(env PORTFOLIO_MAX_BTC_BETA 오버라이드 지원)."""
        raw = os.getenv("PORTFOLIO_MAX_BTC_BETA", "").strip()
        if raw:
            try:
                val = float(raw)
                if 0.3 <= val <= 3.0:
                    return val
            except ValueError:
                pass
        return cls.PORTFOLIO_MAX_BTC_BETA

    @classmethod
    def get_auto_breakeven_trigger_pct(cls, is_swing: bool, is_major: bool) -> float:
        """전략·종목군별 자동 본전 보장(Auto Break-Even) 발동 고점 수익률을 반환한다."""
        if is_swing:
            return (
                cls.SWING_MAJOR_AUTO_BREAKEVEN_TRIGGER_PCT
                if is_major
                else cls.SWING_ALT_AUTO_BREAKEVEN_TRIGGER_PCT
            )
        return cls.AUTO_BREAKEVEN_TRIGGER_PCT

    @classmethod
    def get_breakeven_stop_pct(cls, is_swing: bool, is_major: bool, tp_stage: int = 0) -> float:
        """전략·종목군·분할익절 단계별 본전 보장 스탑 마진을 반환한다."""
        if is_swing:
            if is_major:
                return cls.SWING_MAJOR_BREAKEVEN_STOP_PCT
            # 알트 스윙은 1차 분할익절(+8.0%) 체결 후에만 +1.5% 수익 보존선으로 상향한다.
            return cls.SWING_BREAKEVEN_STOP_PCT if tp_stage >= 1 else cls.SWING_ALT_AUTO_BREAKEVEN_STOP_PCT
        return cls.BREAKEVEN_STOP_PCT

    # 1-4. 신규 상장 단타(NEW_LISTING) 전용 파라미터 — 4H/1H 이력 부족 시 소액 단타 경로
    # 기본값은 후보 분석·감사만 수행하는 관찰 모드다. 실주문은 거래소별 명시 설정이 있어야 한다.
    NEW_LISTING_ENABLED: bool = True
    NEW_LISTING_ENFORCEMENT: bool = False
    NEW_LISTING_MIN_5M_COMPLETED: int = 5
    NEW_LISTING_MAX_AGE_HOURS: int = 72
    NEW_LISTING_MIN_TRADE_VALUE_24H: float = 2_000_000_000.0
    NEW_LISTING_MIN_TRADE_VALUE_24H_RISK_OFF: float = 3_000_000_000.0
    NEW_LISTING_MIN_CHANGE_RATE: float = 0.015
    NEW_LISTING_MAX_CHANGE_RATE: float = 0.050
    NEW_LISTING_MIN_CHANGE_RATE_RISK_OFF: float = 0.020
    NEW_LISTING_MAX_CHANGE_RATE_RISK_OFF: float = 0.040
    NEW_LISTING_MIN_RS: float = 0.010
    NEW_LISTING_MIN_RS_RISK_OFF: float = 0.015
    NEW_LISTING_ALPHA_THRESHOLD_NORMAL: int = 75
    NEW_LISTING_ALPHA_THRESHOLD_NIGHT: int = 80
    NEW_LISTING_ALPHA_THRESHOLD_RISK_OFF: int = 80
    NEW_LISTING_ALPHA_THRESHOLD_NIGHT_RISK_OFF: int = 85
    NEW_LISTING_ALLOC_RATIO: float = 0.15
    NEW_LISTING_STOP_LOSS_PCT: float = 0.025
    NEW_LISTING_HARD_STOP_PCT: float = 0.040
    NEW_LISTING_TARGET_PCT: float = 0.050
    NEW_LISTING_PARTIAL_TP_PCT: float = 0.030
    NEW_LISTING_PARTIAL_TP_RATIO: float = 0.50
    NEW_LISTING_TRAILING_START_PCT: float = 0.040
    NEW_LISTING_TRAILING_DROP_PCT: float = 0.020
    NEW_LISTING_TIME_STOP_SECONDS: int = 3600
    NEW_LISTING_EARLY_EXIT_SECONDS: int = 1800
    NEW_LISTING_EARLY_EXIT_MIN_PNL_PCT: float = -0.50  # 조기탈출 손익률 하한 (% 표시 단위)
    NEW_LISTING_EARLY_EXIT_MAX_PNL_PCT: float = 0.30   # 조기탈출 손익률 상한 (% 표시 단위)
    NEW_LISTING_MAX_PER_CYCLE: int = 1
    NEW_LISTING_MAX_OPEN_POSITIONS: int = 1
    NEW_LISTING_REENTRY_COOLDOWN_SEC: float = 3600.0
    NEW_LISTING_VOLUME_RATIO_MIN: float = 1.2
    NEW_LISTING_RSI_MIN: float = 50.0
    NEW_LISTING_RSI_MAX: float = 82.0
    NEW_LISTING_BREAKOUT_LOOKBACK_BARS: int = 3

    # 1-4-1. 개미털기 유동성 스윕(SHAKEOUT_SWEEP) 역이용 전용 파라미터 (Stop Hunt Reversal)
    SHAKEOUT_SWEEP_ENABLED: bool = True
    SHAKEOUT_SWEEP_LOOKBACK_BARS: int = 24            # 직전 전저점 탐색 구간 (최근 24봉 = 120분 전저점 유의미한 스윕)
    SHAKEOUT_SWEEP_MIN_LOWER_SHADOW_RATIO: float = 0.50 # 캔들 전체 진폭 대비 아랫꼬리 최소 비율 (50% 이상)
    SHAKEOUT_SWEEP_MIN_LOWER_SHADOW_RATIO_RISK_OFF: float = 0.60 # 약세장 아랫꼬리 최소 비율 (60% 이상)
    SHAKEOUT_SWEEP_MAX_UPPER_SHADOW_RATIO: float = 0.25 # 캔들 전체 진폭 대비 윗꼬리 최대 허용 비율 (25% 이하)
    SHAKEOUT_SWEEP_VOLUME_RATIO_MIN: float = 1.6       # 직전 20봉 평균 대비 최소 거래량 배수 (1.6배 이상)
    SHAKEOUT_SWEEP_VOLUME_RATIO_MIN_RISK_OFF: float = 1.8 # 약세장 고래 매수세 최소 거래량 배수 (1.8배 이상)
    SHAKEOUT_SWEEP_RECLAIM_BUFFER_RATIO: float = 1.001  # 전저점 재탈환(Reclaim) 기준 (전저점의 100.1% 이상 종가/현재가 형성)
    SHAKEOUT_SWEEP_ALLOC_RATIO: float = 0.70           # 기본 비중 대비 배분 비율 (70%로 안전 진입)
    SHAKEOUT_SWEEP_MIN_STOP_PCT: float = 0.010         # 최소 손절폭 (-1.0%)
    SHAKEOUT_SWEEP_MAX_STOP_PCT: float = 0.020         # 최대 허용 손절폭 (-2.0%, 꼬리가 너무 길면 리스크 캡)
    SHAKEOUT_SWEEP_TARGET_PCT: float = 0.040           # 기본 목표 수익률 (+4.0%)
    SHAKEOUT_SWEEP_PARTIAL_TP_1_PCT: float = 0.030     # 1차 익절 +3.0% (수량 50%)
    SHAKEOUT_SWEEP_PARTIAL_TP_2_PCT: float = 0.060     # 2차 익절 +6.0% (수량 25%)
    SHAKEOUT_SWEEP_TIME_STOP_SECONDS: int = 2700       # 45분 타임스탑 (V자 반등 지연 시 조기 탈출)
    SHAKEOUT_SWEEP_ALPHA_THRESHOLD_NORMAL: int = 70    # 정상장 알파 승인 점수 (70점으로 상향)
    SHAKEOUT_SWEEP_ALPHA_THRESHOLD_BULL: int = 70      # 상승장 알파 승인 점수 (70점으로 상향)
    SHAKEOUT_SWEEP_ALPHA_THRESHOLD_RISK_OFF: int = 75  # 약세장 알파 승인 점수 (75점으로 상향)
    SHAKEOUT_SWEEP_RSI_MIN: float = 30.0               # 과매도 탈출 수용 RSI 하한 (30.0 이상)
    SHAKEOUT_SWEEP_PCT_B_MIN: float = 0.10             # 볼린저밴드 하단권 수용 %B 하한 (0.10 이상)

    @classmethod
    def is_shakeout_sweep_enabled(cls, exchange: str | None = None) -> bool:
        """개미털기 역이용 매수 활성화 여부를 반환한다. 거래소별 설정 우선."""
        env_val = cls._get_new_listing_env_value("SHAKEOUT_SWEEP_ENABLED", exchange)
        if env_val in ("true", "1", "yes", "y", "on", "enable", "enabled"):
            return True
        if env_val in ("false", "0", "no", "n", "off", "disable", "disabled"):
            return False
        return cls.SHAKEOUT_SWEEP_ENABLED

    @classmethod
    def _get_new_listing_env_value(cls, setting: str, exchange: str | None = None) -> str:
        """거래소별 설정을 우선해 다른 거래소의 실주문 정책이 섞이지 않게 한다."""
        exchange_key = str(exchange or "").strip().upper()
        if exchange_key == "UPBIT":
            exchange_value = os.getenv(f"{exchange_key}_{setting}", "").strip()
            if exchange_value:
                return exchange_value.lower()
        return os.getenv(setting, "").strip().lower()

    @classmethod
    def is_new_listing_enabled(cls, exchange: str | None = None) -> bool:
        """신규상장 후보 분석 활성 여부를 반환한다. 거래소별 설정이 공통 설정보다 우선한다."""
        env_val = cls._get_new_listing_env_value("NEW_LISTING_ENABLED", exchange)
        if env_val in ("true", "1", "yes", "y", "on", "enable", "enabled"):
            return True
        if env_val in ("false", "0", "no", "n", "off", "disable", "disabled"):
            return False
        return cls.NEW_LISTING_ENABLED

    # 1-5. 동적 슬롯(Dynamic Slots) 및 시장 레짐별 자본 노출도(Exposure) 정책
    SWING_ONLY_MODE: bool = True                 # 단타 폐지 및 스윙(1H/4H 추세 추종) 전용 모드 기본 활성화
    DYNAMIC_SLOTS_ENABLED: bool = True           # 레짐 연동 동적 슬롯 모드 기본 활성화
    DYNAMIC_SLOT_SAFETY_MAX_POSITIONS: int = 8   # 동적 슬롯 모드 물리적 안전 상한선 (최대 동시 보유 8종목)

    # 레짐별 최대 총 투자 노출도 (Max Total Exposure) - 25~30% 비중 3종목 이상 동시 보유 허용
    REGIME_MAX_EXPOSURE: dict[str, float] = {
        "BULL_TREND": 0.90,  # 강세장: 자산의 최대 90%까지 적극 투자 (현금 10% 버퍼)
        "NORMAL": 0.80,      # 횡보/일반: 자산의 최대 80% 투자 (현금 20% 확보)
        "RISK_OFF": 0.70,    # 조정/약세: 자산의 최대 70%까지 주도주 집중 매수 허용 (현금 30% 버퍼)
        "CRASH": 0.00,       # 급락/위기: 신규 매수 0% 차단
    }

    # 레짐별 스윙 허용 한도 (스윙 슬롯 캡)
    REGIME_SWING_CAP: dict[str, int] = {
        "BULL_TREND": 8,     # 강세장: 스윙 무제한 허용 (안전 상한선 8개 및 익스포저 90% 내에서 자율 확장)
        "NORMAL": 4,         # 횡보/일반: BTC 횡보 시 알트/메이저 스윙 슬롯 확대 (최대 4개)
        "RISK_OFF": 2,       # 조정/약세(유연형): 비쇼크 구간에서 RS 주도주 알트 스윙 최대 2개 허용
        "CRASH": 0,          # 급락/위기: 전면 금지
    }

    # 스윙 전용 스크리너 및 1H/4H 추세 추종 진입 정책
    SWING_MIN_TRADE_VALUE_KRW: float = 10_000_000_000.0  # 스윙 일반 알트 최소 24h 거래대금 (100억 원)
    SWING_MAJOR_SCORE_BONUS: float = 15.0                # 스윙 스크리너 메이저 가산점 (알트 강세장 편향 완화)
    SWING_RISK_OFF_MIN_RS_PCT: float = 1.5               # RISK_OFF 유연형 스윙 최소 상대강도 (+1.5% 이상)
    SWING_MIN_ALPHA_SCORE: int = 55                      # 스윙 최소 알파 점수
    SWING_MIN_ALPHA_SCORE_RISK_OFF: int = 60             # RISK_OFF 유연형 스윙 최소 알파 점수
    SWING_MAX_RSI: float = 70.0                          # 스윙 5분봉 단기 과열 상한 (단기 꼭지 추격 방지)
    SWING_MAX_PCT_B: float = 0.75                        # 스윙 5분봉 볼린저 %B 단기 과열 상한
    SWING_MIN_DISTANCE_BELOW_HIGH: float = 0.003         # 스윙 5분봉 직전 12봉 고점 대비 최소 눌림 이격(0.3%)
    SWING_1H_EMA20_MIN_RATIO: float = 1.000              # 1H 현재가 >= 1H EMA20 지지 비율
    SWING_1H_EMA_ALIGNMENT_RATIO: float = 0.995          # 1H EMA20 >= 1H EMA50 * 0.995 정배열 유지 비율

    @classmethod
    def is_swing_only_mode(cls, exchange: str | None = None) -> bool:
        """단타 폐지 및 스윙 전용 모드 활성화 여부를 반환한다. 거래소별 설정 우선."""
        env_val = cls._get_new_listing_env_value("SWING_ONLY_MODE", exchange)
        if env_val in ("true", "1", "yes", "y", "on", "enable", "enabled"):
            return True
        if env_val in ("false", "0", "no", "n", "off", "disable", "disabled"):
            return False
        return cls.SWING_ONLY_MODE

    @classmethod
    def is_dynamic_slots_enabled(cls, exchange: str | None = None) -> bool:
        """시장 레짐 연동 동적 슬롯 활성화 여부를 반환한다. 거래소별 설정 우선."""
        env_val = cls._get_new_listing_env_value("DYNAMIC_SLOTS_ENABLED", exchange)
        if env_val in ("true", "1", "yes", "y", "on", "enable", "enabled"):
            return True
        if env_val in ("false", "0", "no", "n", "off", "disable", "disabled"):
            return False
        return cls.DYNAMIC_SLOTS_ENABLED

    @classmethod
    def get_dynamic_slot_safety_max_positions(cls) -> int:
        raw = os.getenv("DYNAMIC_SLOT_SAFETY_MAX_POSITIONS", "").strip()
        if raw:
            try:
                val = int(raw)
                if val > 0:
                    return val
            except ValueError:
                pass
        return cls.DYNAMIC_SLOT_SAFETY_MAX_POSITIONS

    @classmethod
    def get_regime_max_exposure(cls, regime: str, default: float = 0.55) -> float:
        regime_key = str(regime or "NORMAL").upper()
        env_key = f"REGIME_{regime_key}_MAX_EXPOSURE"
        raw = os.getenv(env_key, "").strip()
        if raw:
            try:
                val = float(raw)
                if 0.0 <= val <= 1.0:
                    return val
            except ValueError:
                pass
        return cls.REGIME_MAX_EXPOSURE.get(regime_key, default)

    @classmethod
    def get_regime_swing_cap(cls, regime: str, default: int = 1) -> int:
        regime_key = str(regime or "NORMAL").upper()
        return cls.REGIME_SWING_CAP.get(regime_key, default)

    @classmethod
    def is_new_listing_enforcement_enabled(cls, exchange: str | None = None) -> bool:
        """명시 설정 전에는 신규상장 진입을 관찰 모드로 유지하고 실주문을 차단한다."""
        env_val = cls._get_new_listing_env_value("NEW_LISTING_ENFORCEMENT", exchange)
        if env_val in ("true", "1", "yes", "y", "on", "enable", "enabled"):
            return True
        if env_val in ("false", "0", "no", "n", "off", "disable", "disabled"):
            return False
        return cls.NEW_LISTING_ENFORCEMENT

    @classmethod
    def get_new_listing_max_age_hours(cls) -> int:
        raw = os.getenv("NEW_LISTING_MAX_AGE_HOURS", "").strip()
        if raw:
            try:
                val = int(raw)
                if val > 0:
                    return val
            except ValueError:
                pass
        return cls.NEW_LISTING_MAX_AGE_HOURS

    @classmethod
    def get_new_listing_min_trade_value_24h(cls, btc_regime: str = "NORMAL") -> float:
        regime_upper = str(btc_regime or "NORMAL").upper()
        env_key = "NEW_LISTING_MIN_TRADE_VALUE_24H"
        raw = os.getenv(env_key, "").strip()
        if raw:
            try:
                val = float(raw)
                if val > 0:
                    return val
            except ValueError:
                pass
        if regime_upper == "RISK_OFF":
            return cls.NEW_LISTING_MIN_TRADE_VALUE_24H_RISK_OFF
        return cls.NEW_LISTING_MIN_TRADE_VALUE_24H

    # 2. 익절 및 트레일링 스탑 (추세추종 러너 전략: 1차 30% 익절 + 잔여 70% 랠리 추종)
    PARTIAL_TP_PCT: float = 0.050        # 기본 1차 익절 기준 호환 별칭 (+5.0%)
    PARTIAL_TP_1_PCT: float = 0.060      # 1차 +6.0% 도달 시 분할 익절 (초기 수익 일부만 확정)
    PARTIAL_TP_1_RATIO: float = 0.30     # 1차 익절 비중 30% (70% 러너 물량 유지)
    PARTIAL_TP_2_PCT: float = 0.150      # 2차 +15.0% 도달 시 분할 익절
    PARTIAL_TP_2_RATIO: float = 0.30     # 2차 익절 비중 (원금의 30%, 나머지 40% 끝까지 추종)
    BREAKEVEN_STOP_PCT: float = 0.005    # 1차 익절 완료 후 본전 보장 스탑 (+0.5% 안전 마진)
    BREAKEVEN_MIN_PROFIT_PCT: float = 0.020 # 본전/상향 스탑(TIGHTEN_STOP) 발동에 필요한 최소 수익률 (+2.0%)
    TRAILING_START_PCT: float = 0.050    # +5.0% 트레일링 스탑 활성화
    TRAILING_DROP_PCT: float = 0.045     # 최고점 대비 4.5% 하락 시 시장가 청산 (급등 중 흔들기 버퍼)
    TRAILING_ATR_MULTIPLIER: float = 1.5 # 트레일링 스탑 노이즈 방어용 ATR 승수 (1.5배)
    MIN_TRAILING_GAP_PCT: float = 0.015  # 트레일링/상향 손절가 최소 여유 마진 (+1.5%)
    MIN_PROFIT_BUFFER_PCT: float = 0.015 # 최소 보장 마진 (+1.5%)

    # 2-1. 알트코인 포지션 사이징 집중화 정책 (종목당 시드의 20~30% 집중 투입)
    DEFAULT_ALT_ALLOC_PCT: float = 0.25  # 알트코인 기본 목표 배분 비중 25%
    MAX_ALT_ALLOC_PCT: float = 0.30      # 알트코인 단일 종목 최대 비중 상한 30%
    MIN_ALT_ALLOC_PCT: float = 0.20      # 알트코인 단일 종목 최소 비중 하한 20%
    NIGHT_SESSION_MAX_ALLOC_PCT: float = 0.20 # 심야 세션(00:00~06:00) 최대 비중 20% 캡

    # 2-2. RISK_OFF 레짐 하 알트코인 리스크 통제 정책 (주도주 집중 매수)
    RISK_OFF_MAX_ALT_ALLOC_PCT: float = 0.25      # RISK_OFF 시 알트 최대 비중 25%
    RISK_OFF_MAX_ALT_BUDGET_KRW: float = 400000.0 # RISK_OFF 시 알트 1종목 최대 매수 금액 40만 원 캡
    RISK_OFF_MIN_ORDERBOOK_RATIO: float = 1.00    # RISK_OFF 시 최소 요구 호가 잔량비 (매수벽 >= 매도벽)
    RISK_OFF_MACD_SOFT_PASS_ALPHA: int = int(os.getenv("RISK_OFF_MACD_SOFT_PASS_ALPHA", "80"))  # RISK_OFF 고알파(80+)·1H지지 시 MACD 기울기 완화
    RISK_OFF_MACD_SOFT_PASS_ALLOC_RATIO: float = float(os.getenv("RISK_OFF_MACD_SOFT_PASS_ALLOC_RATIO", "0.70"))  # MACD 완화 진입 시 비중 보정 계수
    RISK_OFF_ALLOW_RS_LEADER_BREAKOUT: bool = os.getenv("RISK_OFF_ALLOW_RS_LEADER_BREAKOUT", "false").strip().lower() in {"1", "true", "yes", "on"}
    RISK_OFF_RS_LEADER_BREAKOUT_MIN_ALPHA: int = 82  # RISK_OFF RS 주도주 제한적 돌파 최소 알파 점수
    RISK_OFF_RS_LEADER_BREAKOUT_ALLOC_RATIO: float = 0.35  # RISK_OFF RS 주도주 제한적 돌파 비중 계수
    PULLBACK_SOFT_PASS_MIN_ALPHA: int = int(os.getenv("PULLBACK_SOFT_PASS_MIN_ALPHA", "999"))  # 기본 비활성(백테스트 상 전고점 0.6% 마진 유지가 유리)
    PULLBACK_SOFT_PASS_MAX_PCT_B: float = 0.70
    PULLBACK_SOFT_PASS_ALLOC_RATIO: float = 0.75
    NORMAL_MIN_ORDERBOOK_RATIO: float = 0.95      # NORMAL 시 최소 요구 호가 잔량비 (매도벽 우위 진입 차단)
    BULL_MIN_ORDERBOOK_RATIO: float = 0.95        # BULL_TREND 시 최소 요구 호가 잔량비 (매도벽 우위 진입 차단)
    MIN_ENTRY_ATR_PCT: float = 0.25               # 비메이저 알트코인 최소 진입 변동성 (ATR% < 0.25% 극저탄력 횡보 배제)

    @classmethod
    def get_min_orderbook_ratio(cls, regime: str = "NORMAL") -> float:
        """레짐별 최소 요구 호가 잔량비(매수벽/매도벽)를 반환한다."""
        regime_upper = str(regime or "NORMAL").upper()
        if regime_upper == "RISK_OFF":
            return cls.RISK_OFF_MIN_ORDERBOOK_RATIO
        if regime_upper == "BULL_TREND":
            return cls.BULL_MIN_ORDERBOOK_RATIO
        return cls.NORMAL_MIN_ORDERBOOK_RATIO

    @classmethod
    def get_risk_off_max_alt_alloc_pct(cls) -> float:
        raw = os.getenv("RISK_OFF_MAX_ALT_ALLOC_PCT", "").strip()
        if raw:
            try:
                val = float(raw)
                if 0.0 < val <= 1.0:
                    return val
            except ValueError:
                pass
        return cls.RISK_OFF_MAX_ALT_ALLOC_PCT

    @classmethod
    def get_risk_off_max_alt_budget_krw(cls) -> float:
        raw = os.getenv("RISK_OFF_MAX_ALT_BUDGET_KRW", "").strip()
        if raw:
            try:
                val = float(raw)
                if val > 0:
                    return val
            except ValueError:
                pass
        return cls.RISK_OFF_MAX_ALT_BUDGET_KRW

    # 3. 시간 기반 청산 (타임스탑) & 15분 모멘텀 조기 탈출 & 쿨다운
    MOMENTUM_EARLY_EXIT_SECONDS: int = 2700 # 45분 모멘텀 소멸 조기 본전 탈출 (2700초로 유예 확대)
    MOMENTUM_EARLY_EXIT_BARS_5M: int = 9   # 5분봉 9개 캔들
    TIME_STOP_SECONDS: int = 14400        # 240분(4시간) 타임스탑 (추세 랠리 대기 시간 확대)
    TIME_STOP_SECONDS_NORMAL: int = 14400 # 정상장 240분 타임스탑
    TIME_STOP_SECONDS_RISK_OFF: int = 14400 # RISK_OFF 약세장에서도 240분 타임스탑 유지
    TIME_STOP_MAX_HOLD_SECONDS: int = 21600 # 지지선 유지 시 최대 360분(6시간) 유예
    TIME_STOP_BARS_5M: int = 48           # 5분봉 48개 = 240분 (백테스트 캔들 단위)
    TIME_STOP_BARS_5M_RISK_OFF: int = 48  # RISK_OFF 백테스트 캔들 단위 (48봉)
    TIME_STOP_MAX_HOLD_BARS_5M: int = 72  # 최대 유예 72봉 (360분)
    TIME_STOP_BREAKEVEN_MIN_PNL_PCT: float = 0.003  # 타임스탑 실질 본전 기본 기준 (+0.30% 완충 마진 확보)
    PENNY_STOCK_PRICE_THRESHOLD: float = 10.0      # 단가 10원 미만 초저가 코인 기준
    PENNY_STOCK_BEP_MIN_PNL_PCT: float = 0.0055   # 초저가주 수수료/슬리피지 방어 실질 본전 (+0.55%)
    DEFAULT_BEP_MIN_PNL_PCT: float = 0.0035       # 일반 코인 실질 본전 (+0.35%)
    COOLDOWN_STOP_LOSS_SEC: float = 1800.0  # 손절 후 쿨다운 30분 (연속 손절 방어)
    COOLDOWN_TIME_STOP_SEC: float = 600.0   # 타임스탑 횡보 청산 후 쿨다운 10분
    COOLDOWN_TP_SEC: float = 300.0          # 트레일링 익절 후 쿨다운 5분 (2차 랠리 조기 참여)
    COOLDOWN_DAILY_LOSS_LIMIT_SEC: float = float(os.getenv("COOLDOWN_DAILY_LOSS_LIMIT_SEC", "10800.0"))  # 당일 손절 한도 도달 시 쿨다운 3시간 (180분)
    MAX_DAILY_LOSSES_PER_MARKET: int = int(os.getenv("MAX_DAILY_LOSSES_PER_MARKET", "2"))  # 당일 종목당 최대 허용 손절 횟수
    REENTRY_BUFFER_PCT: float = 0.012       # 직전 청산가 대비 최소 돌파/눌림목 갭 버퍼 (+1.2%)
    REENTRY_FILTER_EXPIRY_SEC: float = 2700.0  # 직전 청산가 갭 필터 유지 시간 (45분)

    @classmethod
    def get_effective_breakeven_min_pct(
        cls,
        current_price: float,
        fee_rate: float = 0.0005,
        tick_ratio: float = 0.0,
    ) -> float:
        """
        종목 단가 및 왕복 거래 수수료, 호가 틱 비율을 감안한 실질 본전 최소 수익률(단위: 비율, 예: 0.0035 = +0.35%)을 반환한다.
        초저가주(10원 미만) 및 1호가 비율이 큰 종목은 호가 틱 갭·슬리피지를 방어하기 위해 더 높은 완충 마진을 요구한다.
        """
        round_trip_fee = max(0.0, float(fee_rate or 0.0)) * 2.0
        base = (
            max(cls.PENNY_STOCK_BEP_MIN_PNL_PCT, round_trip_fee + 0.0030)
            if (current_price > 0 and current_price < cls.PENNY_STOCK_PRICE_THRESHOLD)
            else max(cls.DEFAULT_BEP_MIN_PNL_PCT, round_trip_fee + 0.0015)
        )
        safe_tick_ratio = max(0.0, float(tick_ratio or 0.0))
        if safe_tick_ratio > 0:
            # 최소 2호가 슬리피지 + 수수료 + 여유 버퍼(0.10%)를 확보해 마이너스 본전방어를 방지한다.
            base = max(base, round_trip_fee + safe_tick_ratio * 2.0 + 0.0010)
        return base


    # 4. 하드 안전 게이트 (Hard Safety Gates) & 상대 강도(RS) 임계값
    ALPHA_BUY_THRESHOLD: int = 70        # 7대 팩터 복합 알파 승인 점수 (100점 만점, 잡매매 방지 70점 상향)
    ALPHA_BUY_THRESHOLD_NORMAL: int = 70 # 정상장 7대 팩터 복합 알파 승인 점수 (70점)
    ALPHA_BUY_THRESHOLD_RISK_OFF: int = 72 # 약세장(RISK_OFF) 단타 승인 점수 (균형 완화: 80 -> 72)
    RS_MIN_RISK_OFF: float = 0.008       # RISK_OFF 시 BTC 대비 최소 상대 강도 (+0.8% 초과 주도주)
    MIN_TRADE_VALUE_RISK_OFF: float = 1_000_000_000.0  # 약세장 최소 24시간 거래대금 10억 원 (기존 20억 -> 10억 하향)
    MIN_ASSET_PRICE_KRW: float = float(os.getenv("MIN_ASSET_PRICE_KRW", "0.0001"))  # 초저가 코인 제한 전면 해제 (기본 0.0001원, 0원 이하만 차단)
    RSI_MIN_NORMAL: float = 42.0         # 정상장 저점 반등 확인용 RSI 최소치
    RSI_MAX_NORMAL: float = 75.0         # 정상장 과열 추격 완화용 RSI 최대치 (강한 수급 구간 허용)
    RSI_MIN_RISK_OFF: float = 42.0       # RISK_OFF 저점 반등 확인용 RSI 최소치
    RSI_MAX_RISK_OFF: float = 70.0       # RISK_OFF 추격 허용 RSI 최대치 (주도주 반등 수용)
    PCT_B_MIN: float = 0.20              # 볼린저 밴드 %B 최소치
    PCT_B_MAX: float = 0.70              # NORMAL/BULL_TREND 상단권 과열 차단 상한 (0.70으로 상투 차단)
    PCT_B_MAX_RISK_OFF: float = 0.72     # RISK_OFF 상단 과열 차단 상한 (균형 완화: 0.65 -> 0.72)
    PULLBACK_PCT_B_MIN_NORMAL: float = 0.25  # 정상장 저점권 반등 후보 하한
    PULLBACK_PCT_B_MAX_NORMAL: float = 0.70  # 정상장 저점권 반등 후보 상한
    PULLBACK_PCT_B_MIN_RISK_OFF: float = 0.28  # RISK_OFF 반등 후보 하한
    PULLBACK_PCT_B_MAX_RISK_OFF: float = 0.72  # RISK_OFF 반등 후보 상한 (균형 완화: 0.65 -> 0.72)
    PULLBACK_LOOKBACK_BARS: int = 12      # 최근 지지 저점 산정에 사용하는 5분봉 수
    PULLBACK_MAX_DISTANCE_NORMAL: float = 0.035  # 정상장 최근 저점 대비 최대 허용 거리 (+3.5% 이내 눌림)
    PULLBACK_MAX_DISTANCE_RISK_OFF: float = 0.045  # RISK_OFF 최근 저점 대비 최대 허용 거리 (+4.5% 이내 눌림, 6.5% 과열 차단)
    MAX_MA20_DISPARITY: float = 1.050    # MA20 대비 최대 이격도 +5.0% (추세 초입 진입 폭 확대)
    MAX_MA20_DISPARITY_MOMENTUM: float = 1.080 # MA20 대비 모멘텀 돌파 최대 이격도 +8.0% (급등 돌파 캔들 수용)
    MAX_UPPER_SHADOW_RATIO: float = 0.35 # 캔들 윗꼬리 최대 허용 비율 (피뢰침 덤핑 차단 35%로 엄격화)
    MA_ALIGNMENT_RATIO: float = 0.995    # MA5 >= MA20 * 0.995
    PULLBACK_MA_ALIGNMENT_RATIO: float = 0.990  # 저점 반등은 MA20 아래 1% 이내 회복까지 허용
    RISK_OFF_ALLOC_RATIO: float = 1.0    # 알트코인 독립 매수: BTC 약세 레짐이어도 알트코인 진입 비중 100% 정상 유지
    MTF_EMA20_RATIO_NORMAL: float = 0.980        # 정상장 1시간봉 EMA20 지지선 기준 (-2.0% 이내 지지선)
    MTF_EMA20_RATIO_RISK_OFF: float = 0.980      # 약세장(RISK_OFF) 1시간봉 EMA20 지지선 기준 (-2.0% 이내 엄격 지지, 역추세 방어)
    MTF_EMA20_RATIO: float = 0.980               # 기본 호환 별칭

    @classmethod
    def get_mtf_ema20_ratio(cls, btc_regime: str = "NORMAL") -> float:
        """BTC 레짐별 1시간봉 EMA20 지지선 허용 비율을 반환한다."""
        regime_upper = str(btc_regime or "NORMAL").upper()
        if regime_upper == "RISK_OFF":
            return cls.MTF_EMA20_RATIO_RISK_OFF
        return cls.MTF_EMA20_RATIO_NORMAL


    # 4-0. AI 단독 자율 승인 (AI Direct Entry) 안전 비활성화
    # 로컬 퀀트 관망(allow_buy=False) 상태의 힘 빠진 종목을 AI가 뇌피셜 매수하는 행위를 원천 차단하기 위해 기본 False 적용.
    ENABLE_AI_DIRECT_ENTRY: bool = False
    AI_DIRECT_ENTRY_ALLOC_RATIO: float = 0.50
    AI_DIRECT_ENTRY_MIN_ALPHA: int = 50  # 로컬 관망 종목이 AI 분석 대상이 되기 위한 최소 싹수 점수 (기본 50점)
    AI_DIRECT_OVERRIDE_MIN_SCORE: int = 75  # AI가 로컬 룰을 뒤집고 단독 승인하기 위한 최소 AI 스코어 (75점)
    AI_DIRECT_ENTRY_MAX_24H_GAIN_PCT: float = 0.20  # 당일 상승률 +20.0%까지 급등 추세 추종 허용

    # 4-0-2. BTC 매크로 쇼크 필터 (Macro Shock Filter)
    # BTC 15분 -0.8% 급락 또는 실제 1시간 -1.2% 급락 발생 시 알트코인 휩소 진입을 차단하는 30분 쿨다운
    MACRO_SHOCK_RECENT_DROP_PCT: float = 0.008   # 15분 기준 -0.8%
    MACRO_SHOCK_1H_DROP_PCT: float = 0.012       # 1시간 기준 -1.2% (실제 직전 1H 대비 급락 포착)
    MACRO_SHOCK_COOLDOWN_SEC: float = 1800.0     # 30분 쿨다운
    ENABLE_V_SHAPE_SHOCK_RELEASE: bool = True    # V자 반등 시 조기 해제 활성화
    V_SHAPE_REBOUND_THRESHOLD: float = 0.015     # 저점 대비 +1.5% 이상 반등
    V_SHAPE_VOLUME_RATIO: float = 1.8            # 20이평 거래량 대비 1.8배(180%) 이상
    # Groq 거시 인텔리전스 CAUTION_PULLBACK의 RISK_OFF 격상 최소 위험도 (극단적 공포 지수 등으로 인한 과도한 RISK_OFF 방지)
    GROQ_CAUTION_PULLBACK_RISK_OFF_MIN_SCORE: int = 65
    _MACRO_SHOCK_STATE: dict[str, dict[str, Any]] = {}
    _MACRO_SHOCK_LOCK = threading.RLock()

    @classmethod
    def set_macro_shock(cls, scope: str, until_ts: float, reason: str = "", trough_price: float = 0.0) -> None:
        """거래소 스코프별 매크로 쇼크 쿨다운 상태를 등록한다."""
        sc = str(scope or "global").strip().lower()
        with cls._MACRO_SHOCK_LOCK:
            cls._MACRO_SHOCK_STATE[sc] = {
                "until_ts": float(until_ts),
                "reason": str(reason),
                "updated_at": time.time(),
                "trough_price": float(trough_price),
                "shock_time": time.time(),
            }

    @classmethod
    def clear_macro_shock(cls, scope: str, reason: str = "") -> bool:
        """지정한 거래소 스코프의 매크로 쇼크 쿨다운만 격리 해제한다."""
        sc = str(scope or "global").strip().lower()
        with cls._MACRO_SHOCK_LOCK:
            if sc in cls._MACRO_SHOCK_STATE:
                del cls._MACRO_SHOCK_STATE[sc]
                return True
            return False

    @classmethod
    def check_macro_shock_v_shape_release(
        cls,
        candles_5m: list[dict[str, Any]],
        scope: str = "",
    ) -> tuple[bool, dict[str, Any]]:
        """
        매크로 쇼크 쿨다운 상태에서 BTC가 저점 대비 +1.5% 이상 거래량(180%+)을 동반한
        V자 반등을 달성했는지 판정하여 쿨다운을 조기 해제한다.
        """
        sc = str(scope or "global").strip().lower()
        entry = cls._MACRO_SHOCK_STATE.get(sc) or cls._MACRO_SHOCK_STATE.get("global")
        if not entry:
            return False, {}

        now = time.time()
        until_ts = float(entry.get("until_ts", 0.0))
        if now >= until_ts:
            return False, {}

        if not cls.ENABLE_V_SHAPE_SHOCK_RELEASE:
            return False, {}

        if not candles_5m or len(candles_5m) < 3:
            return False, {}

        cur_p = float(candles_5m[0].get("trade_price", 0.0))
        if cur_p <= 0:
            return False, {}

        # 최근 30분(최대 6개 5분봉) 내 최저가 탐색
        lookback = min(len(candles_5m), 6)
        recent_lows = [
            float(c.get("low_price") or c.get("trade_price") or 0.0)
            for c in candles_5m[:lookback]
        ]
        recent_lows = [low_val for low_val in recent_lows if low_val > 0]
        recorded_trough = float(entry.get("trough_price", 0.0))
        if recorded_trough > 0:
            recent_lows.append(recorded_trough)

        if not recent_lows:
            return False, {}

        with cls._MACRO_SHOCK_LOCK:
            trough = min(recent_lows)
            # 저점 갱신 저장
            if trough < recorded_trough or recorded_trough <= 0:
                entry["trough_price"] = trough

        rebound_ratio = (cur_p - trough) / trough if trough > 0 else 0.0

        # 거래량 검증: 최근 2봉 최대 거래량 vs 20이평 거래량
        vol_0 = float(candles_5m[0].get("candle_acc_trade_volume", 0.0) or 0.0)
        vol_1 = float(candles_5m[1].get("candle_acc_trade_volume", 0.0) or 0.0) if len(candles_5m) > 1 else 0.0
        recent_vol = max(vol_0, vol_1)

        vols_20 = [
            float(c.get("candle_acc_trade_volume", 0.0) or 0.0)
            for c in candles_5m[:min(len(candles_5m), 20)]
        ]
        vol_ma20 = sum(vols_20) / len(vols_20) if vols_20 else 0.0
        volume_ratio = recent_vol / vol_ma20 if vol_ma20 > 0 else 1.0

        if rebound_ratio >= cls.V_SHAPE_REBOUND_THRESHOLD and volume_ratio >= cls.V_SHAPE_VOLUME_RATIO:
            cls.clear_macro_shock(
                sc,
                reason=f"V자 반등 조기 해제 (반등 +{rebound_ratio*100:.2f}%, 거래량 {volume_ratio:.1f}배)",
            )
            return True, {
                "rebound_pct": round(rebound_ratio * 100.0, 2),
                "volume_ratio": round(volume_ratio, 2),
                "trough_price": trough,
                "current_price": cur_p,
            }

        return False, {
            "rebound_pct": round(rebound_ratio * 100.0, 2),
            "volume_ratio": round(volume_ratio, 2),
            "trough_price": trough,
            "current_price": cur_p,
        }

    @classmethod
    def is_macro_shock_active(cls, scope: str = "") -> tuple[bool, float, str]:
        """거래소 스코프별 매크로 쇼크 쿨다운 활성 여부와 남은 시간, 사유를 반환한다."""
        sc = str(scope or "global").strip().lower()
        now = time.time()
        with cls._MACRO_SHOCK_LOCK:
            entry = cls._MACRO_SHOCK_STATE.get(sc) or cls._MACRO_SHOCK_STATE.get("global")
            if entry:
                until_ts = float(entry.get("until_ts", 0.0))
                if now < until_ts:
                    return True, until_ts, str(entry.get("reason", ""))
            return False, 0.0, ""

    # 4-0-3. 박스권/횡보 레짐 가변 타이트 손절 (Dynamic Regime Tight Stop)
    STOP_LOSS_PCT_SIDEWAYS: float = 0.015       # 박스권/횡보 기본 손절선 -1.5% (기존 -2.2% 대비 축소)
    TIME_STOP_SECONDS_SIDEWAYS: int = 1800      # 박스권/횡보 타임스탑 30분 (기존 45분 대비 단축)

    # 4-0-1. 로컬 퀀트 고알파 자율 매수 (Local Autonomous Buy)
    # AI 예산이 소진되었거나(일일 쿼터 페이싱/사이클 상한 초과), AI 분석기가 비활성/에러일 때,
    # 로컬 퀀트 룰이 매수를 승인(allow_buy=True)하고 시스템 정규 알파 기준(70점)을 넘으면 AI 없이 100% 정상 비중으로 자율 매수를 집행한다.
    LOCAL_AUTONOMOUS_BUY_ENABLED: bool = True
    LOCAL_AUTONOMOUS_BUY_MIN_ALPHA: int = 75
    LOCAL_AUTONOMOUS_BUY_ALLOC_RATIO: float = 1.00

    @classmethod
    def is_local_autonomous_buy_enabled(cls) -> bool:
        """환경 변수 또는 클래스 속성을 통해 로컬 퀀트 자율 매수 활성화 여부를 확인"""
        env_val = os.getenv("LOCAL_AUTONOMOUS_BUY_ENABLED", "").strip().lower()
        if env_val in ("true", "1", "yes", "y", "enable", "enabled"):
            return True
        if env_val in ("false", "0", "no", "n", "disable", "disabled"):
            return False
        return cls.LOCAL_AUTONOMOUS_BUY_ENABLED

    @classmethod
    def get_local_autonomous_buy_min_alpha(cls) -> int:
        """로컬 퀀트 자율 매수를 위한 최소 알파 점수 (시스템 정규 매수 기준 75점으로 상향)"""
        env_val = os.getenv("LOCAL_AUTONOMOUS_BUY_MIN_ALPHA", "").strip()
        if env_val.isdigit():
            return max(50, min(100, int(env_val)))
        return cls.LOCAL_AUTONOMOUS_BUY_MIN_ALPHA

    @classmethod
    def get_local_autonomous_buy_alloc_ratio(cls) -> float:
        """로컬 퀀트 자율 매수 시 진입 비중 배수 (기본 1.00, 정규 비중 100% 집행)"""
        env_val = os.getenv("LOCAL_AUTONOMOUS_BUY_ALLOC_RATIO", "").strip()
        if env_val:
            try:
                val = float(env_val)
                if 0.1 <= val <= 1.0:
                    return val
            except ValueError:
                pass
        return cls.LOCAL_AUTONOMOUS_BUY_ALLOC_RATIO

    @classmethod
    def is_ai_direct_entry_enabled(cls) -> bool:
        """환경 변수 또는 클래스 속성을 통해 AI 단독 진입 허용 여부를 안전하게 확인"""
        env_val = os.getenv("ENABLE_AI_DIRECT_ENTRY", "").strip().lower()
        if env_val in ("true", "1", "yes", "y", "enable", "enabled"):
            return True
        if env_val in ("false", "0", "no", "n", "disable", "disabled"):
            return False
        return cls.ENABLE_AI_DIRECT_ENTRY

    @classmethod
    def get_ai_direct_entry_min_alpha(cls) -> int:
        """AI 단독 진입 허용을 위한 최소 알파 점수 (기본 80점)"""
        env_val = os.getenv("AI_DIRECT_ENTRY_MIN_ALPHA", "").strip()
        if env_val.isdigit():
            return max(50, min(100, int(env_val)))
        return cls.AI_DIRECT_ENTRY_MIN_ALPHA

    # 4-2. 급락 후 반등 전용 정책: 일반 RISK_OFF 기준을 낮추지 않고, 별도·축소 비중으로만 사용한다.
    RECOVERY_REBOUND_ENABLED: bool = True
    # 반등 전용 조건을 통과한 경우에만 실제 주문 경로를 허용한다.
    RECOVERY_REBOUND_LIVE_ENABLED: bool = True
    RECOVERY_REBOUND_ALPHA_THRESHOLD: int = 75
    RECOVERY_REBOUND_RS_MIN: float = 0.015
    RECOVERY_REBOUND_MTF_EMA20_RATIO: float = 0.990
    RECOVERY_REBOUND_ALLOC_RATIO: float = 0.35

    # 4-1. 공격형 모멘텀 돌파는 미완성 봉이 아닌 최신 확정봉만으로 평가한다.
    MOMENTUM_BREAKOUT_ALPHA_THRESHOLD_NORMAL: int = 72
    MOMENTUM_BREAKOUT_ALPHA_THRESHOLD_RISK_OFF: int = 75 # 약세장 75점 엄선
    MOMENTUM_BREAKOUT_ALPHA_THRESHOLD_NIGHT: int = 78
    MOMENTUM_BREAKOUT_ALPHA_THRESHOLD_NIGHT_RISK_OFF: int = 78 # 심야 78점 일원화
    MOMENTUM_BREAKOUT_VOLUME_RATIO_MIN: float = 1.20  # 가짜 돌파 방어: 거래량 1.20배 이상 유의미한 증가 시에만 돌파 매수 허용
    MOMENTUM_BREAKOUT_LOOKBACK_BARS: int = 12         # 직전 12봉(60분 = 1시간) 전고점 돌파 확인
    MOMENTUM_BREAKOUT_RSI_MIN: float = 52.0
    MOMENTUM_BREAKOUT_RSI_MAX: float = 82.0
    MOMENTUM_BREAKOUT_RS_MIN: float = 0.008
    MOMENTUM_BREAKOUT_MTF_EMA20_RATIO: float = 0.970
    MOMENTUM_BREAKOUT_ALLOC_RATIO: float = 1.00  # 모멘텀 돌파 진입 시 슬롯 100% 풀 비중 투입
    # 확장 후반 추격은 수익 기회를 열되, 초입보다 작은 금액으로만 첫 주문을 허용한다.
    MOMENTUM_EXTENDED_ALPHA_THRESHOLD_RISK_OFF: int = 70
    MOMENTUM_EXTENDED_ALPHA_THRESHOLD_NIGHT_RISK_OFF: int = 75
    MOMENTUM_EXTENDED_ALLOC_RATIO: float = 0.60  # 확장 후반 진입 비중 상향 (기존 0.30 -> 0.60)
    # 모멘텀 초입 허용 구간 확대 (+8.0% 이하)
    MOMENTUM_EARLY_MAX_CHANGE_RATE: float = 0.080

    # RS 주도주(독자 강세 종목) 특례 정책
    RS_LEADER_MIN_RS: float = 0.020                 # BTC 대비 상대강도 +2.0% 이상
    RS_LEADER_EARLY_MAX_CHANGE_RATE: float = 0.150  # 주도주 모멘텀 초입(+15.0% 이하) 확장 허용
    RS_LEADER_BREAKOUT_TOLERANCE: float = 0.992     # 직전 고점 99.2% 이상 근접 지지 양봉 허용
    RS_LEADER_ALPHA_THRESHOLD_RISK_OFF: int = 50    # 알트코인 독립 매수: RISK_OFF 시 RS 주도주 임계값 50점 일원화 (적극 매수)

    @classmethod
    def get_momentum_breakout_alloc_ratio(cls) -> float:
        """모멘텀 돌파 진입 비중 반환 (환경 변수 MOMENTUM_BREAKOUT_ALLOC_RATIO 지원)"""
        raw = os.getenv("MOMENTUM_BREAKOUT_ALLOC_RATIO", "").strip()
        if raw:
            try:
                val = float(raw)
                if 0.0 < val <= 1.0:
                    return val
            except ValueError:
                pass
        return cls.MOMENTUM_BREAKOUT_ALLOC_RATIO

    @classmethod
    def get_momentum_extended_alloc_ratio(cls) -> float:
        """모멘텀 확장 후반 진입 비중 반환 (환경 변수 MOMENTUM_EXTENDED_ALLOC_RATIO 지원)"""
        raw = os.getenv("MOMENTUM_EXTENDED_ALLOC_RATIO", "").strip()
        if raw:
            try:
                val = float(raw)
                if 0.0 < val <= 1.0:
                    return val
            except ValueError:
                pass
        return cls.MOMENTUM_EXTENDED_ALLOC_RATIO

    @classmethod
    def get_momentum_early_max_change_rate(cls, relative_strength: float = 0.0) -> float:
        """환경 변수 또는 기본 상한 반환. RS 주도주(RS >= 2.0%)는 기본 최대 15.0%까지 초입으로 인정"""
        raw = os.getenv("MOMENTUM_EARLY_MAX_CHANGE_RATE", "").strip()
        if raw:
            try:
                val = float(raw)
                if val > 0.0:
                    return val
            except ValueError:
                pass
        if relative_strength >= cls.RS_LEADER_MIN_RS:
            raw_leader = os.getenv("RS_LEADER_EARLY_MAX_CHANGE_RATE", "").strip()
            if raw_leader:
                try:
                    val_leader = float(raw_leader)
                    if val_leader > 0.0:
                        return val_leader
                except ValueError:
                    pass
            return cls.RS_LEADER_EARLY_MAX_CHANGE_RATE
        return cls.MOMENTUM_EARLY_MAX_CHANGE_RATE

    # 5. 거시 시장 리스크 및 거래소 비용
    BTC_CRASH_THRESHOLD_PCT: float = 0.015  # BTC 15분 -1.5% 급락 시 차단
    FEE_RATE: float = 0.0005             # 편도 수수료 0.05% (업비트 KRW 마켓 표준)
    SLIPPAGE_RATE: float = 0.001         # 편도 슬리피지 0.10%
    MIN_ORDER_KRW: float = 5000.0        # 최소 주문금액
    MAX_DAILY_LOSS_PCT: float = 0.05     # 일일 손실 한도 5%
    # 초기 호가 관측은 단일 스냅샷 왜곡을 막기 위해 중립값으로 감쇠한다.
    ORDERBOOK_MIN_SAMPLES_CANDIDATE: int = 3
    # RISK_OFF는 성과 검증 전 현행 축소 비중을 유지하며 자동 차단을 활성화하지 않는다.
    RISK_OFF_POLICY_MODE: str = "reduced_size"
    RISK_OFF_BLOCK_ENABLED: bool = False
    RISK_OFF_MIN_SAMPLE_CANDIDATE: int = 30

    # 6. 심야 세션 (00:00 ~ 07:00 KST) 동적 필터 및 비중 정책
    NIGHT_SESSION_START_HOUR: int = 0
    NIGHT_SESSION_END_HOUR: int = 7
    ALPHA_BUY_THRESHOLD_NIGHT: int = 75           # 심야 정상장 알파 승인 점수 (60 -> 75 상향)
    ALPHA_BUY_THRESHOLD_NIGHT_RISK_OFF: int = 75  # 심야 약세장 엄선 알파 승인 점수 (균형 완화: 80 -> 75)
    NIGHT_SESSION_ALLOC_RATIO: float = 0.50       # 심야 진입 자금 비중 50% 축소
    NIGHT_PARTIAL_TP_1_PCT: float = 0.015         # 심야 1차 분할 익절 +1.5% (조기 수익 확정)
    NIGHT_TIME_STOP_SECONDS: int = 5400           # 심야 90분 단축 타임스탑
    NIGHT_TRADE_VALUE_MULTIPLIER: float = 1.5     # 심야 최소 거래대금 1.5배 상향


def calculate_position_stop(avg_price: float, is_swing: bool, is_new_listing: bool, is_bull: bool) -> float:
    """확정 평단과 전략에 따른 공통 기본 손절선을 계산한다."""
    if is_swing:
        pct = StrategyPolicy.SWING_STOP_LOSS_PCT
    elif is_new_listing:
        pct = StrategyPolicy.NEW_LISTING_STOP_LOSS_PCT
    elif is_bull:
        pct = StrategyPolicy.BULL_STOP_LOSS_PCT
    else:
        pct = StrategyPolicy.STOP_LOSS_PCT
    return avg_price * (1.0 - pct)


def _round_indicator_value(value: float, reference_price: float | None = None) -> float:
    """저가 알트코인의 MACD·ATR·VWAP·BB 값이 소수 둘째 자리 반올림으로 0.0으로 소실되지 않도록 적응형 반올림한다."""
    ref = abs(reference_price) if (reference_price is not None and reference_price != 0) else abs(value)
    if ref >= 100.0:
        return round(value, 2)
    if ref >= 1.0:
        return round(value, 4)
    if ref >= 0.01:
        return round(value, 6)
    return round(value, 8)


def calculate_planned_entry_price_cap(
    entry_price: float,
    current_price: float,
    orderbook: dict[str, Any] | None = None,
    *,
    is_swing: bool = False,
    is_high_conviction: bool = False,
    buffer_pct: float | None = None,
    tick_size: float = 0.0,
    min_ticks: int | None = None,
    max_buffer_pct: float | None = None,
) -> float:
    """
    스마트오더 최초 제출 및 미체결 재정정에 공통 적용할 계획 진입가 상한(planned_entry_price)을 계산한다.
    - 스윙 또는 고확신(alpha >= 65, MOMENTUM_BREAKOUT, NEW_LISTING)이고 호가 스프레드가 0.50% 이내일 때만
      허용 추격 버퍼(+0.15% 기본, tick_size 제공 시 최소 min_ticks 틱)를 부여한다.
    - 틱 버퍼를 적용하더라도 max_buffer_pct(기본 +0.35%) 및 current_price 기준 상한을 넘지 않는다.
    """
    if entry_price <= 0:
        return entry_price
    if not (is_swing or is_high_conviction) or current_price <= 0:
        return entry_price
    if orderbook:
        units = orderbook.get("orderbook_units") or []
        if units:
            best_ask = float(units[0].get("ask_price", 0.0) or 0.0)
            best_bid = float(units[0].get("bid_price", 0.0) or 0.0)
            if best_ask <= 0 or best_bid <= 0 or ((best_ask - best_bid) / best_bid) > 0.0050:
                return entry_price
    eff_buffer = (
        float(buffer_pct)
        if buffer_pct is not None
        else float(getattr(StrategyPolicy, "LIMIT_ORDER_CHASE_BUFFER_PCT", 0.0015))
    )
    if eff_buffer <= 0:
        return entry_price
    eff_max_buffer = (
        float(max_buffer_pct)
        if max_buffer_pct is not None
        else max(eff_buffer, float(getattr(StrategyPolicy, "LIMIT_ORDER_CHASE_MAX_PCT", 0.0035)))
    )
    eff_min_ticks = (
        int(min_ticks)
        if min_ticks is not None
        else int(getattr(StrategyPolicy, "LIMIT_ORDER_CHASE_MIN_TICKS", 1))
    )
    pct_cap = min(entry_price * (1.0 + eff_buffer), current_price * (1.0 + eff_buffer))
    capped = pct_cap
    if tick_size > 0 and eff_min_ticks > 0:
        tick_cap = entry_price + (float(tick_size) * eff_min_ticks)
        abs_max_cap = min(entry_price * (1.0 + eff_max_buffer), current_price * (1.0 + eff_max_buffer))
        capped = min(max(pct_cap, tick_cap), abs_max_cap)
    return max(entry_price, capped)


def calculate_partial_tp_limit_price(
    orderbook: dict[str, Any] | None,
    avg_buy_price: float = 0.0,
    adjust_price_fn: Any = None,
) -> float | None:
    """
    수익권 1차/2차 분할익절 지정가 제출용 최우선 매도호가(Ask 1)를 반환한다.
    - 호가 미조회, 비정상 가격, 평단가 미만(수익권 훼손)인 경우 None을 반환해 시장가 폴백을 유도한다.
    """
    if not orderbook or not isinstance(orderbook, dict):
        return None
    units = orderbook.get("orderbook_units") or []
    if not units or not isinstance(units[0], dict):
        return None
    try:
        best_ask = float(units[0].get("ask_price", 0.0) or 0.0)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(best_ask) or best_ask <= 0:
        return None
    if callable(adjust_price_fn):
        try:
            adj = float(adjust_price_fn(best_ask, side="ask"))
            if math.isfinite(adj) and adj > 0:
                best_ask = adj
            else:
                return None
        except Exception:
            return None
    if avg_buy_price > 0 and best_ask < avg_buy_price:
        return None
    return best_ask


def calculate_rsi_wilder(prices: list[float], period: int = 14) -> float:
    """Wilder RMA 기반 표준 RSI를 계산한다 (calculate_rsi SSOT 위임)."""
    return calculate_rsi(prices, period=period)


def classify_btc_macro_regime(
    candles_1d: list[dict[str, Any]],
    period: int | None = None,
    buffer_ratio: float | None = None,
) -> dict[str, Any]:
    """
    BTC 일봉 확정봉 EMA(기본 60) 기반 거시 레짐 판정 (SSOT).
    - 진행 중인 당일 일봉을 제외(`select_completed_candles`)해 재페인트·위상차 휩소를 차단한다.
    - 확정봉이 period 미만이면 Fail-Closed(`MACRO_UNKNOWN`, `allow_trend_swing=False`)를 반환한다.
    """
    ema_period = int(period if period is not None else StrategyPolicy.MACRO_BTC_EMA_PERIOD)
    buf = float(buffer_ratio if buffer_ratio is not None else StrategyPolicy.MACRO_BTC_BULL_BUFFER_RATIO)
    completed = select_completed_candles(candles_1d or [], minimum_count=ema_period)
    if not completed:
        return {
            "macro_regime": "MACRO_UNKNOWN",
            "btc_close": 0.0,
            "ema100": 0.0,
            "gap_pct": 0.0,
            "btc_1d_ema20": 0.0,
            "ema20_gap_pct": 0.0,
            "ema20_slope_1d": 0.0,
            "recovery_eligible": False,
            "recovery_reason": "",
            "allow_trend_swing": False,
            "reason": f"BTC 일봉 확정봉 부족(<{ema_period}일, Fail-Closed 추세 스윙 차단)",
        }
    closes = [float(c.get("trade_price", 0.0) or 0.0) for c in completed]
    btc_close = closes[0]
    ema_val = calculate_ema(closes, ema_period)
    if btc_close <= 0 or ema_val <= 0:
        return {
            "macro_regime": "MACRO_UNKNOWN",
            "btc_close": 0.0,
            "ema100": 0.0,
            "gap_pct": 0.0,
            "btc_1d_ema20": 0.0,
            "ema20_gap_pct": 0.0,
            "ema20_slope_1d": 0.0,
            "recovery_eligible": False,
            "recovery_reason": "",
            "allow_trend_swing": False,
            "reason": "BTC 일봉 가격 이상(Fail-Closed 추세 스윙 차단)",
        }
    gap_pct = (btc_close - ema_val) / ema_val * 100.0
    btc_7d_change_pct: float | None = None
    if len(closes) >= 8 and closes[7] > 0:
        btc_7d_change_pct = round((closes[0] / closes[7]) - 1.0, 6)
    is_bull = btc_close >= ema_val * buf
    macro_regime = "MACRO_BULL" if is_bull else "MACRO_BEAR"

    # 관찰 전용 MACRO_RECOVERY 보조 판정 (실거래 allow_trend_swing 계약에는 영향 없음)
    rec_period = int(StrategyPolicy.MACRO_RECOVERY_EMA_PERIOD)
    ema20_val = calculate_ema(closes, rec_period) if len(closes) >= rec_period else 0.0
    ema20_prev = calculate_ema(closes[1:], rec_period) if len(closes) >= rec_period + 1 else 0.0
    ema20_gap_pct = ((btc_close - ema20_val) / ema20_val * 100.0) if ema20_val > 0 else 0.0
    ema20_slope_1d = ((ema20_val - ema20_prev) / ema20_prev) if ema20_prev > 0 else 0.0
    rec_slope_ok = (not StrategyPolicy.MACRO_RECOVERY_REQUIRE_SLOPE_UP) or (ema20_slope_1d > 0.0)
    rec_7d_ok = (
        btc_7d_change_pct is not None
        and btc_7d_change_pct > StrategyPolicy.MACRO_RECOVERY_MIN_BTC_7D_PCT
    )
    recovery_eligible = bool(
        (not is_bull)
        and ema20_val > 0
        and btc_close >= ema20_val
        and rec_7d_ok
        and rec_slope_ok
    )
    recovery_reason = ""
    if recovery_eligible and btc_7d_change_pct is not None:
        recovery_reason = (
            f"1D 종가 >= EMA{rec_period} ({ema20_gap_pct:+.2f}%), "
            f"BTC 7d {btc_7d_change_pct * 100:+.2f}%, "
            f"EMA{rec_period} 기울기 {ema20_slope_1d * 100:+.3f}%"
        )

    candle_start = candle_end = None
    # 거래 시각(timestamp) 대신 계산에 사용한 봉의 실제 시작 필드를 사용한다.
    for key, source_tz in (("candle_date_time_utc", timezone.utc), ("candle_date_time_kst", KST)):
        raw_start = completed[0].get(key)
        if isinstance(raw_start, str):
            try:
                parsed = datetime.fromisoformat(raw_start.replace("Z", "+00:00"))
                start_kst = parsed.replace(tzinfo=parsed.tzinfo or source_tz).astimezone(KST)
                end_kst = start_kst + timedelta(days=1)
            except (ValueError, OverflowError):
                continue
            candle_start = start_kst.isoformat(timespec="seconds")
            candle_end = end_kst.isoformat(timespec="seconds")
            break
    return {
        "macro_regime": macro_regime,
        "btc_close": _round_indicator_value(btc_close, btc_close),
        "ema100": _round_indicator_value(ema_val, ema_val),
        "gap_pct": round(gap_pct, 2),
        "btc_7d_change_pct": btc_7d_change_pct,
        "btc_1d_ema20": _round_indicator_value(ema20_val, ema20_val) if ema20_val > 0 else 0.0,
        "ema20_gap_pct": round(ema20_gap_pct, 2),
        "ema20_slope_1d": round(ema20_slope_1d, 6),
        "recovery_eligible": recovery_eligible,
        "recovery_reason": recovery_reason,
        "btc_1d_candle_start": candle_start,
        "btc_1d_candle_end": candle_end,
        "allow_trend_swing": is_bull,
        "reason": (
            f"BTC 일봉 확정 종가 {btc_close:,.0f}원 "
            f"{'>=' if is_bull else '<'} 1D EMA{ema_period} {ema_val:,.0f}원 ({gap_pct:+.2f}%)"
        ),
    }


def _calculate_wilder_atr_1h(completed_1h: list[dict[str, Any]], period: int = 14) -> float:
    """최신순 1H 확정봉 기준 Wilder RMA ATR을 계산한다."""
    if not completed_1h or len(completed_1h) < period + 1:
        return 0.0
    chrono = list(reversed(completed_1h))
    trs = [float(chrono[0].get("high_price", 0.0) or 0.0) - float(chrono[0].get("low_price", 0.0) or 0.0)]
    for i in range(1, len(chrono)):
        h = float(chrono[i].get("high_price", 0.0) or 0.0)
        lo = float(chrono[i].get("low_price", 0.0) or 0.0)
        pc = float(chrono[i - 1].get("trade_price", 0.0) or 0.0)
        trs.append(max(h - lo, abs(h - pc), abs(lo - pc)))
    atr_val = sum(trs[1 : period + 1]) / period
    for tr in trs[period + 1 :]:
        atr_val = (atr_val * (period - 1) + tr) / period
    return atr_val


def mean_reversion_signal_1h(
    candles_1h: list[dict[str, Any]],
    orderbook: dict[str, Any] | None = None,
    market: str = "",
    *,
    current_price: float = 0.0,
    is_btc_crashing: bool = False,
    is_macro_shock: bool = False,
    btc_7d_change_pct: float | None = None,
) -> dict[str, Any]:
    """
    하락장(MACRO_BEAR) 관찰용 1H 과매도 평균회귀(MEAN_REVERSION) 진입 신호 판정.
    - 확정 1H 봉만 사용: Wilder RSI(14) <= 25, BB(20) z-score <= -2.0, 확정 양봉 반등
    - 횡보장 필터: btc_7d_change_pct 제공 시 |BTC 7d| <= 8.0% 충족 필수
    - 동적 손절: clamp(2.0 * ATR_1H, 1.5%, 6.0%), 목표가: entry + 1.5R
    - BTC CRASH / 매크로 쇼크 / 호가 매도벽 / 0 이하 가격은 Fail-Closed 차단
    """
    base_fail = {
        "allow_buy": False,
        "entry_type": "MEAN_REVERSION",
        "entry_price": 0.0,
        "stop_loss": 0.0,
        "target_price": 0.0,
        "rsi_wilder": 50.0,
        "bb_z": 0.0,
        "atr_1h": 0.0,
        "sl_pct": 0.0,
        "btc_7d_change_pct": btc_7d_change_pct,
        "reason": "",
    }
    # 사후 분석 시 차단 사유와 실제 과매도 여부를 함께 볼 수 있도록, 캔들이 충분하면 지표를 먼저 관찰용으로 채운다.
    completed = select_completed_candles(candles_1h or [], minimum_count=25)
    closes: list[float] = []
    last_close = 0.0
    last_open = 0.0
    entry_p = 0.0
    rsi_w = 50.0
    bb_z = 0.0
    atr_1h = 0.0
    if completed:
        closes = [float(c.get("trade_price", 0.0) or 0.0) for c in completed]
        last_bar = completed[0]
        last_close = closes[0]
        last_open = float(last_bar.get("opening_price", last_close) or last_close)
        entry_p = float(current_price) if current_price > 0 else last_close
        if entry_p > 0 and last_close > 0:
            rsi_w = calculate_rsi_wilder(closes, 14)
            subset20 = closes[:20]
            mean20 = sum(subset20) / 20.0
            var20 = sum((x - mean20) ** 2 for x in subset20) / 20.0
            std20 = math.sqrt(var20)
            bb_z = ((last_close - mean20) / std20) if std20 > 0 else 0.0
            atr_1h = _calculate_wilder_atr_1h(completed, 14)
            base_fail["rsi_wilder"] = rsi_w
            base_fail["bb_z"] = round(bb_z, 3)
            base_fail["atr_1h"] = _round_indicator_value(atr_1h, entry_p)

    if is_btc_crashing or is_macro_shock:
        base_fail["reason"] = "BTC 급락/매크로 쇼크 중 평균회귀 진입 차단"
        return base_fail
    if btc_7d_change_pct is not None and abs(float(btc_7d_change_pct)) > StrategyPolicy.MR_BTC_7D_MAX_ABS_CHANGE_PCT:
        base_fail["reason"] = (
            f"평균회귀 비횡보 추세장 차단 (|BTC 7d| {abs(float(btc_7d_change_pct))*100:.2f}% "
            f"> {StrategyPolicy.MR_BTC_7D_MAX_ABS_CHANGE_PCT*100:.1f}%)"
        )
        return base_fail
    if market and (not StrategyPolicy.MR_ALLOW_MAJORS) and is_major_market(market):
        base_fail["reason"] = "메이저 평균회귀 비활성화"
        return base_fail

    if not completed:
        base_fail["reason"] = "1H 확정봉 부족(<25개) 평균회귀 보류"
        return base_fail
    if entry_p <= 0 or last_close <= 0:
        base_fail["reason"] = "가격 오류 평균회귀 차단"
        return base_fail

    # 호가 매도벽 검증 (약세장 기준 적용)
    if orderbook:
        total_ask = float(orderbook.get("total_ask_size", 0.0) or 0.0)
        total_bid = float(orderbook.get("total_bid_size", 0.0) or 0.0)
        if total_ask > 0:
            ob_ratio = total_bid / total_ask
            min_ob = StrategyPolicy.get_min_orderbook_ratio("RISK_OFF")
            if ob_ratio < min_ob:
                base_fail["reason"] = f"평균회귀 호가 매도벽 우세 차단 ({ob_ratio:.2f} < {min_ob:.2f})"
                return base_fail

    is_bull_bar = last_close > last_open

    if rsi_w > StrategyPolicy.MR_RSI_MAX:
        base_fail["reason"] = f"1H Wilder RSI 과매도 미달 ({rsi_w:.1f} > {StrategyPolicy.MR_RSI_MAX:.1f})"
        return base_fail
    if bb_z > StrategyPolicy.MR_BB_Z_MAX:
        base_fail["reason"] = f"1H BB z-score 과매도 미달 ({bb_z:.2f} > {StrategyPolicy.MR_BB_Z_MAX:.2f})"
        return base_fail
    if StrategyPolicy.MR_REQUIRE_BULL_CANDLE and not is_bull_bar:
        base_fail["reason"] = "직전 1H 확정봉 양봉 반등 미확인"
        return base_fail
    if atr_1h <= 0:
        base_fail["reason"] = "1H ATR 산출 불가 평균회귀 차단"
        return base_fail

    raw_sl_pct = (StrategyPolicy.MR_ATR_SL_MULTIPLIER * atr_1h) / entry_p
    sl_pct = max(StrategyPolicy.MR_MIN_SL_PCT, min(StrategyPolicy.MR_MAX_SL_PCT, raw_sl_pct))
    sl_dist = entry_p * sl_pct
    stop_loss = _round_indicator_value(entry_p - sl_dist, entry_p)
    target_price = _round_indicator_value(entry_p + (StrategyPolicy.MR_TP_R_MULTIPLE * sl_dist), entry_p)
    return {
        "allow_buy": True,
        "entry_type": "MEAN_REVERSION",
        "entry_price": _round_indicator_value(entry_p, entry_p),
        "stop_loss": stop_loss,
        "target_price": target_price,
        "rsi_wilder": rsi_w,
        "bb_z": round(bb_z, 3),
        "atr_1h": _round_indicator_value(atr_1h, entry_p),
        "sl_pct": round(sl_pct, 4),
        "reason": (
            f"1H 과매도 평균회귀 통과 (RSI={rsi_w:.1f}, BB_Z={bb_z:.2f}, 양봉확정, "
            f"SL=-{sl_pct*100:.2f}%, TP={StrategyPolicy.MR_TP_R_MULTIPLE:.1f}R)"
        ),
    }


def calculate_realtime_severe_drop_threshold(is_swing: bool, is_bull_regime: bool) -> float:
    """실시간 틱 휩소 완충(3초/5틱)을 즉시 우회하는 급락 임계 비율을 반환한다."""
    if is_swing:
        # 스윙 기본 손절(-5.5%) 구간에서 3초/5틱 휩소 검증이 작동하도록 기본 손절선보다 깊게 설정한다.
        return 1.0 - StrategyPolicy.SWING_SEVERE_DROP_PCT
    return 0.950 if is_bull_regime else 0.975


def get_alpha_buy_threshold(btc_regime: str = "NORMAL", is_night: bool | None = None) -> int:
    """BTC 레짐과 심야 여부에 따른 신규 진입 알파 기준을 단일 기준으로 반환한다."""
    regime_upper = str(btc_regime or "NORMAL").upper()
    night_active = is_night if is_night is not None else is_night_session()

    # 점수 표시, 일반 진입, 반등 전용 진입이 같은 심야 보수 기준을 사용해야 한다.
    if night_active:
        if regime_upper == "RISK_OFF":
            return StrategyPolicy.ALPHA_BUY_THRESHOLD_NIGHT_RISK_OFF
        elif regime_upper == "BULL_TREND":
            return StrategyPolicy.ALPHA_BUY_THRESHOLD_NIGHT_BULL
        return StrategyPolicy.ALPHA_BUY_THRESHOLD_NIGHT

    if regime_upper == "RISK_OFF":
        return StrategyPolicy.ALPHA_BUY_THRESHOLD_RISK_OFF
    elif regime_upper == "BULL_TREND":
        return StrategyPolicy.ALPHA_BUY_THRESHOLD_BULL
    return StrategyPolicy.ALPHA_BUY_THRESHOLD_NORMAL


def is_ai_direct_entry_eligible(
    alpha_score: Any,
    btc_regime: str = "NORMAL",
    is_night: bool | None = None,
    change_rate_24h: float = 0.0,
) -> bool:
    """AI 단독 진입은 누락 없는 고품질 알파 점수, 당일 변동률 캡(+8.0% 이내), 레짐 정책을 모두 충족할 때만 허용한다."""
    regime_upper = str(btc_regime or "NORMAL").upper()
    # [옵션 A 정책] 약세장(RISK_OFF, CRASH, BEAR_VOLATILE)에서는 로컬 퀀트 룰 바이패스(AI Direct Entry) 전면 차단
    if regime_upper in ("RISK_OFF", "CRASH", "BEAR_VOLATILE"):
        return False

    try:
        normalized_score = int(alpha_score)
    except (TypeError, ValueError):
        # 점수 누락·형식 오류는 AI 단독 매수의 근거가 될 수 없으므로 fail-closed 처리한다.
        return False

    # 당일 상승률 +8.0% 초과 종목은 고점 과열 추격 매수 차단
    if float(change_rate_24h or 0.0) > StrategyPolicy.AI_DIRECT_ENTRY_MAX_24H_GAIN_PCT:
        return False

    min_required = max(
        getattr(StrategyPolicy, "AI_DIRECT_OVERRIDE_MIN_SCORE", 75),
        get_alpha_buy_threshold(btc_regime, is_night),
    )
    return normalized_score >= min_required


def get_new_listing_alpha_threshold(btc_regime: str = "NORMAL", is_night: bool | None = None) -> int:
    """신규 상장 단타 전용 알파 기준을 레짐·세션별로 반환한다."""
    regime_upper = str(btc_regime or "NORMAL").upper()
    night_active = is_night if is_night is not None else is_night_session()
    if night_active:
        if regime_upper == "RISK_OFF":
            return StrategyPolicy.NEW_LISTING_ALPHA_THRESHOLD_NIGHT_RISK_OFF
        return StrategyPolicy.NEW_LISTING_ALPHA_THRESHOLD_NIGHT
    if regime_upper == "RISK_OFF":
        return StrategyPolicy.NEW_LISTING_ALPHA_THRESHOLD_RISK_OFF
    return StrategyPolicy.NEW_LISTING_ALPHA_THRESHOLD_NORMAL


def is_rs_leader(relative_strength: float = 0.0, btc_regime: str = "NORMAL") -> bool:
    """비트코인 대비 상대강도(RS)가 높고 CRASH가 아닌 독자 강세 주도주인지 판정한다."""
    regime_upper = str(btc_regime or "NORMAL").upper()
    if regime_upper in ("CRASH", "BEAR_VOLATILE"):
        return False
    return relative_strength >= StrategyPolicy.RS_LEADER_MIN_RS


def get_momentum_breakout_alpha_threshold(
    btc_regime: str = "NORMAL",
    is_night: bool | None = None,
    relative_strength: float = 0.0,
    is_weekend: bool | None = None,
) -> int:
    """확정봉 모멘텀 돌파 전용 알파 기준을 반환한다.
    - 주말 저유동성 세션(금 23시 ~ 일 24시): 가짜 돌파 방어를 위해 최소 78점 이상 엄선.
    - 심야 세션: 78점 적용.
    - 정상장: 72점, 상승장: 75점 적용.
    """
    regime_upper = str(btc_regime or "NORMAL").upper()
    night_active = is_night if is_night is not None else is_night_session()
    weekend_active = is_weekend if is_weekend is not None else is_weekend_session()

    if weekend_active:
        base_thresh = (
            StrategyPolicy.MOMENTUM_BREAKOUT_ALPHA_THRESHOLD_NIGHT_BULL
            if (night_active and regime_upper == "BULL_TREND")
            else (StrategyPolicy.MOMENTUM_BREAKOUT_ALPHA_THRESHOLD_NIGHT if night_active else StrategyPolicy.MOMENTUM_BREAKOUT_ALPHA_THRESHOLD_NORMAL)
        )
        return max(StrategyPolicy.WEEKEND_MOMENTUM_ALPHA_THRESHOLD, base_thresh)

    if night_active:
        if regime_upper == "BULL_TREND":
            return StrategyPolicy.MOMENTUM_BREAKOUT_ALPHA_THRESHOLD_NIGHT_BULL
        return StrategyPolicy.MOMENTUM_BREAKOUT_ALPHA_THRESHOLD_NIGHT

    if regime_upper == "BULL_TREND":
        return StrategyPolicy.MOMENTUM_BREAKOUT_ALPHA_THRESHOLD_BULL
    return StrategyPolicy.MOMENTUM_BREAKOUT_ALPHA_THRESHOLD_NORMAL


def get_momentum_extended_alpha_threshold(
    btc_regime: str = "NORMAL",
    is_night: bool | None = None,
    relative_strength: float = 0.0,
) -> int:
    """확장 후반 추격 진입의 AI 알파 기준을 반환한다."""
    regime_upper = str(btc_regime or "NORMAL").upper()
    night_active = is_night if is_night is not None else is_night_session()

    if regime_upper == "RISK_OFF":
        return (
            StrategyPolicy.MOMENTUM_EXTENDED_ALPHA_THRESHOLD_NIGHT_RISK_OFF
            if night_active
            else StrategyPolicy.MOMENTUM_EXTENDED_ALPHA_THRESHOLD_RISK_OFF
        )

    return 75 if is_rs_leader(relative_strength, regime_upper) else 80


def get_shakeout_sweep_alpha_threshold(
    btc_regime: str = "NORMAL",
    is_night: bool | None = None,
) -> int:
    """개미털기 유동성 스윕(SHAKEOUT_SWEEP) 전용 알파 기준을 반환한다."""
    regime_upper = str(btc_regime or "NORMAL").upper()
    night_active = is_night if is_night is not None else is_night_session()

    if night_active:
        if regime_upper == "BULL_TREND":
            return StrategyPolicy.SHAKEOUT_SWEEP_ALPHA_THRESHOLD_BULL + 5
        elif regime_upper == "RISK_OFF":
            return StrategyPolicy.SHAKEOUT_SWEEP_ALPHA_THRESHOLD_RISK_OFF + 5
        return StrategyPolicy.SHAKEOUT_SWEEP_ALPHA_THRESHOLD_NORMAL + 5

    if regime_upper == "BULL_TREND":
        return StrategyPolicy.SHAKEOUT_SWEEP_ALPHA_THRESHOLD_BULL
    elif regime_upper == "RISK_OFF":
        return StrategyPolicy.SHAKEOUT_SWEEP_ALPHA_THRESHOLD_RISK_OFF
    return StrategyPolicy.SHAKEOUT_SWEEP_ALPHA_THRESHOLD_NORMAL


def evaluate_shakeout_sweep_setup(
    candles: list[dict[str, Any]],
    current: float,
    rsi: float,
    pct_b: float,
    lookback_bars: int = StrategyPolicy.SHAKEOUT_SWEEP_LOOKBACK_BARS,
    btc_regime: str = "NORMAL",
) -> tuple[bool, str, float, dict[str, Any]]:
    """
    5분봉 캔들과 지표를 기반으로 개미털기(유동성 스윕 & 지지선 재탈환) 패턴을 정량 평가한다.
    반환값: (passed: bool, reason: str, sweep_low: float, details: dict)
    """
    if not candles or len(candles) < max(21, lookback_bars + 2):
        return False, "캔들 데이터 부족", current, {}

    c0 = candles[0]
    high_0 = float(c0.get("high_price", current) or current)
    low_0 = float(c0.get("low_price", current) or current)
    open_0 = float(c0.get("opening_price", current) or current)
    close_0 = float(c0.get("trade_price", current) or current)
    vol_0 = float(c0.get("candle_acc_trade_volume", 0.0) or 0.0)

    candle_range = high_0 - low_0
    if candle_range <= 0:
        return False, "캔들 진폭 0", low_0, {}

    regime_upper = str(btc_regime or "NORMAL").upper()
    is_risk_off = regime_upper in ("RISK_OFF", "CRASH", "BEAR_VOLATILE")
    required_lower_shadow = (
        StrategyPolicy.SHAKEOUT_SWEEP_MIN_LOWER_SHADOW_RATIO_RISK_OFF
        if is_risk_off
        else StrategyPolicy.SHAKEOUT_SWEEP_MIN_LOWER_SHADOW_RATIO
    )
    required_volume_mult = (
        StrategyPolicy.SHAKEOUT_SWEEP_VOLUME_RATIO_MIN_RISK_OFF
        if is_risk_off
        else StrategyPolicy.SHAKEOUT_SWEEP_VOLUME_RATIO_MIN
    )

    # 1. 직전 N봉 최저점 (직전 지지선)
    prev_candles = candles[1:lookback_bars + 1]
    prev_low = min(float(c.get("low_price", c.get("trade_price", 0.0)) or 0.0) for c in prev_candles)
    if prev_low <= 0:
        return False, "직전 지지선 저점 산출 실패", low_0, {}

    # 2. 스탑 헌팅(저점 이탈) 검증: 캔들 저점이 직전 지지선을 하회했는가?
    sweep_occurred = low_0 < prev_low

    # 3. 재탈환(Reclaim) 검증: 캔들 종가 또는 현재가가 직전 지지선 위로 복귀 마감했는가?
    effective_close = max(close_0, current)
    reclaim_threshold = prev_low * StrategyPolicy.SHAKEOUT_SWEEP_RECLAIM_BUFFER_RATIO
    reclaim_passed = effective_close >= reclaim_threshold

    # 4. 아랫꼬리/윗꼬리 비율 검증 (아랫꼬리 긴 핀바/해머)
    lower_shadow = min(open_0, close_0) - low_0
    upper_shadow = high_0 - max(open_0, close_0)
    lower_shadow_ratio = (lower_shadow / candle_range) if candle_range > 0 else 0.0
    upper_shadow_ratio = (upper_shadow / candle_range) if candle_range > 0 else 0.0

    lower_shadow_passed = lower_shadow_ratio >= required_lower_shadow
    upper_shadow_passed = upper_shadow_ratio <= StrategyPolicy.SHAKEOUT_SWEEP_MAX_UPPER_SHADOW_RATIO

    # 5. 투매 소화 거래량 (직전 20봉 평균 대비)
    prev_volumes = [float(c.get("candle_acc_trade_volume", 0.0) or 0.0) for c in candles[1:21]]
    avg_vol = (sum(prev_volumes) / len(prev_volumes)) if prev_volumes else 0.0
    vol_ratio = (vol_0 / avg_vol) if avg_vol > 0 else 0.0
    volume_passed = avg_vol > 0 and vol_0 >= avg_vol * required_volume_mult

    # 6. 보조지표 과매도 탈출선 검증
    rsi_passed = rsi >= StrategyPolicy.SHAKEOUT_SWEEP_RSI_MIN
    pct_b_passed = pct_b >= StrategyPolicy.SHAKEOUT_SWEEP_PCT_B_MIN

    # 7. 하락 진행 중 칼날 차단 및 반등 턴어라운드(기미) 검증
    # 음봉 몸통이 큰 채로 밀리거나 저점 부근에 머무는 하락 칼날을 배제하고 양봉 또는 확실한 망치형 반등 확인
    body_size = abs(close_0 - open_0)
    is_bullish_or_hammer = (close_0 >= open_0) or (lower_shadow >= body_size * 1.0)
    is_recovering = effective_close >= ((high_0 + low_0) / 2.0) or (current >= close_0)
    turnaround_passed = is_bullish_or_hammer and is_recovering

    passed = (
        sweep_occurred
        and reclaim_passed
        and lower_shadow_passed
        and upper_shadow_passed
        and volume_passed
        and rsi_passed
        and pct_b_passed
        and turnaround_passed
    )

    reason = (
        f"스윕이탈={'통과' if sweep_occurred else '미달'}(저점 {low_0:,.1f} < 전저 {prev_low:,.1f}), "
        f"재탈환={'통과' if reclaim_passed else '미달'}(종가 {effective_close:,.1f} >= 기준 {reclaim_threshold:,.1f}), "
        f"반등기미={'통과' if turnaround_passed else '미달'}, "
        f"아랫꼬리={lower_shadow_ratio:.1%}({'통과' if lower_shadow_passed else '미달'}|기준 {required_lower_shadow:.0%}), "
        f"윗꼬리={upper_shadow_ratio:.1%}({'통과' if upper_shadow_passed else '미달'}), "
        f"거래량배수={vol_ratio:.2f}배({'통과' if volume_passed else '미달'}|기준 {required_volume_mult:.2f}배), "
        f"RSI={rsi:.1f}({'통과' if rsi_passed else '미달'})"
    )

    details = {
        "sweep_occurred": sweep_occurred,
        "reclaim_passed": reclaim_passed,
        "turnaround_passed": turnaround_passed,
        "prev_low": prev_low,
        "sweep_low": low_0,
        "lower_shadow_ratio": round(lower_shadow_ratio, 3),
        "upper_shadow_ratio": round(upper_shadow_ratio, 3),
        "volume_ratio": round(vol_ratio, 2),
        "rsi": round(rsi, 2),
        "pct_b": round(pct_b, 3),
    }

    return passed, reason, low_0, details


def get_time_stop_bars_5m(
    btc_regime: str = "NORMAL",
    is_night: bool | None = None,
    eval_dt: datetime | None = None,
) -> tuple[int, int]:
    """백테스트용 레짐·심야별 타임스탑 봉 수 (profit_bars, max_hold_bars) 반환."""
    regime_upper = str(btc_regime or "NORMAL").upper()
    night_active = is_night if is_night is not None else is_night_session(eval_dt)

    if night_active:
        profit_bars = max(1, int(StrategyPolicy.NIGHT_TIME_STOP_SECONDS / 300))
    elif regime_upper == "BULL_TREND":
        profit_bars = max(1, int(StrategyPolicy.BULL_TIME_STOP_SECONDS / 300))
    else:
        profit_bars = StrategyPolicy.TIME_STOP_BARS_5M

    max_hold_bars = StrategyPolicy.TIME_STOP_MAX_HOLD_BARS_5M
    if regime_upper == "BULL_TREND":
        max_hold_bars = max(1, int(StrategyPolicy.BULL_TIME_STOP_MAX_HOLD_SECONDS / 300))
    return profit_bars, max_hold_bars


class OrderbookFlowTracker:
    """
    호가창 단일 스냅샷 왜곡 방지 및 최근 N회 호가 잔량비 롤링 평균 추적기 (과제 E)
    - 실시간 허매수/허매도(Spoofing) 왜곡 완충
    - 메모리 롤링 큐(최대 5회) 기반 스레드 안전성 보장
    """
    def __init__(self, max_history: int = 5):
        self.max_history = max_history
        self._history: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def record_snapshot(self, market: str, total_bid: float, total_ask: float) -> float:
        """시장별 호가 잔량비를 기록하고 기존 호출자 호환을 위해 평균만 반환한다."""
        ratio = total_bid / total_ask if total_ask > 0 else 1.0
        with self._lock:
            if market not in self._history:
                self._history[market] = []
            buf = self._history[market]
            buf.append(ratio)
            if len(buf) > self.max_history:
                buf.pop(0)
            return sum(buf) / len(buf)

    def get_sample_count(self, market: str) -> int:
        """특정 시장 호가 버퍼의 관측 수를 안전하게 반환한다."""
        with self._lock:
            return len(self._history.get(market, []))


def build_orderbook_tracker_key(market: str, exchange: str = "") -> str:
    """거래소와 마켓을 함께 사용해 서로 다른 주문장 이력을 격리한다."""
    normalized_market = (market or "UNKNOWN_MARKET").upper()
    normalized_exchange = (exchange or "").strip().lower()
    return f"{normalized_exchange}:{normalized_market}" if normalized_exchange else normalized_market


MAJOR_MARKETS = {"KRW-BTC", "BTC", "KRW-ETH", "ETH", "KRW-SOL", "SOL"}


def is_major_market(market: str) -> bool:
    """시가총액 상위 대형 메이저 코인(BTC, ETH, SOL) 여부 판별"""
    if not market:
        return False
    m = str(market).strip().upper()
    return m in MAJOR_MARKETS or m.replace("KRW-", "") in {"BTC", "ETH", "SOL"}


def select_completed_candles(candles: list[dict[str, Any]], minimum_count: int) -> list[dict[str, Any]]:
    """최신순 API 캔들에서 진행 중인 첫 봉을 제외하고 유효한 확정봉만 반환한다."""
    if len(candles) < minimum_count + 1:
        return []
    completed = candles[1:]
    # 가격 필드가 비어 있으면 지표가 정상처럼 계산되지 않도록 신규 진입을 차단한다.
    if any(float(candle.get("trade_price", 0.0) or 0.0) <= 0.0 for candle in completed[:minimum_count]):
        return []
    timestamp_keys = ("candle_date_time_utc", "candle_date_time_kst", "timestamp")
    current_value = next((candles[0].get(key) for key in timestamp_keys if candles[0].get(key) is not None), None)
    completed_value = next((candles[1].get(key) for key in timestamp_keys if candles[1].get(key) is not None), None)
    # 시각이 제공되는 응답에서 최신 봉과 확정 봉의 시간이 같으면 정렬/데이터 오류로 판단한다.
    if current_value is not None and completed_value is not None and current_value == completed_value:
        return []
    return completed


# 글로벌 롤링 호가 추적기 싱글톤
global_orderbook_tracker = OrderbookFlowTracker(max_history=5)



def calculate_rsi(prices: list[float], period: int = 14) -> float:
    """Wilder RMA 기반 표준 RSI를 계산한다 (prices는 최신순 index 0 = 최신)."""
    if not prices or len(prices) < period + 1 or period <= 0:
        return 50.0
    chrono = [float(p) for p in reversed(prices)]
    gains = [max(0.0, chrono[i] - chrono[i - 1]) for i in range(1, len(chrono))]
    losses = [max(0.0, chrono[i - 1] - chrono[i]) for i in range(1, len(chrono))]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for gain_v, loss_v in zip(gains[period:], losses[period:]):
        avg_gain = (avg_gain * (period - 1) + gain_v) / period
        avg_loss = (avg_loss * (period - 1) + loss_v) / period
    if avg_loss <= 0:
        return 50.0 if avg_gain == 0 else 100.0
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def calculate_bollinger_bands(prices: list[float], period: int = 20, num_std: float = 2.0) -> dict[str, float]:
    """Calculate Bollinger Bands (upper, middle, lower, width_pct, %B)."""
    if len(prices) < period:
        current = prices[0] if prices else 0.0
        return {"upper": current * 1.02, "middle": current, "lower": current * 0.98, "width_pct": 4.0, "pct_b": 0.5}

    subset = prices[:period]
    middle = sum(subset) / len(subset)
    variance = sum((x - middle) ** 2 for x in subset) / len(subset)
    std = math.sqrt(variance)

    upper = middle + (num_std * std)
    lower = middle - (num_std * std)
    width_pct = ((upper - lower) / middle) * 100.0 if middle > 0 else 0.0
    pct_b = (prices[0] - lower) / (upper - lower) if (upper - lower) > 0 else 0.5

    ref_p = prices[0] if prices else middle
    return {
        "upper": _round_indicator_value(upper, ref_p),
        "middle": _round_indicator_value(middle, ref_p),
        "lower": _round_indicator_value(lower, ref_p),
        "width_pct": round(width_pct, 2),
        "pct_b": round(pct_b, 2),
    }


def bollinger(prices: list[float], period: int = 20) -> tuple[float, float]:
    """Compatibility helper returning (middle_ma20, pct_b)."""
    bands = calculate_bollinger_bands(prices, period=period)
    return bands["middle"], bands["pct_b"]


def calculate_ema(prices: list[float], period: int) -> float:
    """Calculate Exponential Moving Average (EMA)."""
    if len(prices) < period:
        return sum(prices) / len(prices) if prices else 0.0

    chronological = prices[::-1]
    k = 2.0 / (period + 1)
    ema = sum(chronological[:period]) / period
    for price in chronological[period:]:
        ema = (price * k) + (ema * (1.0 - k))
    return ema


def calculate_ema_series(prices: list[float], period: int) -> list[float]:
    """Calculate full EMA series for chronological prices (oldest-first)."""
    if not prices:
        return []
    if len(prices) < period:
        # Fallback: simple expanding mean
        result = []
        acc = 0.0
        for i, p in enumerate(prices, 1):
            acc += p
            result.append(acc / i)
        return result

    k = 2.0 / (period + 1)
    ema = sum(prices[:period]) / period
    result = [prices[i] for i in range(period - 1)] + [ema]
    for price in prices[period:]:
        ema = (price * k) + (ema * (1.0 - k))
        result.append(ema)
    return result


def calculate_macd(prices: list[float], fast: int = 12, slow: int = 26, signal: int = 9) -> dict[str, Any]:
    """Calculate MACD Line, Signal Line, Histogram and Trend using standard exponential series."""
    if len(prices) < slow + signal:
        return {"macd": 0.0, "signal": 0.0, "hist": 0.0, "trend": "NEUTRAL"}

    chronological = prices[::-1]
    ema_fast_series = calculate_ema_series(chronological, fast)
    ema_slow_series = calculate_ema_series(chronological, slow)

    # Compute MACD series for available overlap
    macd_series = [f - s for f, s in zip(ema_fast_series, ema_slow_series)]
    signal_series = calculate_ema_series(macd_series, signal)

    macd_line = macd_series[-1]
    signal_line = signal_series[-1]
    hist = macd_line - signal_line

    trend = "BULLISH" if macd_line > signal_line and macd_line > 0 else ("BEARISH" if macd_line < signal_line and macd_line < 0 else "NEUTRAL")

    ref_p = prices[0] if prices else 0.0
    return {
        "macd": _round_indicator_value(macd_line, ref_p),
        "signal": _round_indicator_value(signal_line, ref_p),
        "hist": _round_indicator_value(hist, ref_p),
        "trend": trend,
    }


def calculate_atr(candles: list[dict[str, Any]], period: int = 14) -> dict[str, float]:
    """Wilder RMA 기반 ATR 및 가격 대비 백분율(atr_pct)을 계산한다 (candles는 최신순 index 0 = 최신)."""
    if not candles or len(candles) < 2 or period <= 0:
        return {"atr": 0.0, "atr_pct": 2.0}

    chrono = list(reversed(candles))
    true_ranges: list[float] = []
    for index in range(1, len(chrono)):
        candle, previous = chrono[index], chrono[index - 1]
        high = float(candle.get("high_price", 0.0) or 0.0)
        low = float(candle.get("low_price", 0.0) or 0.0)
        prior_close = float(previous.get("trade_price", 0.0) or 0.0)
        true_ranges.append(max(high - low, abs(high - prior_close), abs(low - prior_close)))

    if not true_ranges:
        return {"atr": 0.0, "atr_pct": 2.0}
    if len(true_ranges) < period:
        # 표본 부족 초기 구간만 가용 TR 단순 평균으로 안전 폴백한다.
        atr_val = sum(true_ranges) / len(true_ranges)
    else:
        atr_val = sum(true_ranges[:period]) / period
        for tr_val in true_ranges[period:]:
            atr_val = (atr_val * (period - 1) + tr_val) / period

    current_price = float(candles[0].get("trade_price", 1.0) or 1.0)
    atr_pct = (atr_val / current_price * 100.0) if current_price > 0 else 2.0

    return {
        "atr": _round_indicator_value(atr_val, current_price),
        "atr_pct": round(atr_pct, 4),
    }


def atr(candles: list[dict[str, Any]], period: int = 14) -> float:
    """Compatibility helper returning raw ATR value."""
    return calculate_atr(candles, period=period)["atr"]


def calculate_chandelier_exit(candles: list[dict[str, Any]], period: int = 14, multiplier: float = 1.5) -> float:
    """Calculate Chandelier Exit trailing stop price (Highest High - multiplier * ATR)."""
    if not candles:
        return 0.0
    subset = candles[:min(len(candles), period)]
    highest_high = max(float(c.get("high_price", 0.0)) for c in subset)
    atr_val = atr(candles, period=period)
    return _round_indicator_value(highest_high - (multiplier * atr_val), highest_high)


def classify_btc_regime(
    candles_5m: list[dict[str, Any]],
    candles_1h: list[dict[str, Any]] | None = None,
    crash_threshold_pct: float = 0.015,
) -> dict[str, Any]:
    """Classify BTC market regime into BULL_TREND, NORMAL, RISK_OFF, or CRASH.

    - CRASH: Recent 5m/15m drop >= crash_threshold_pct (1.5%) -> Stop all new buys
    - MACRO_SHOCK: Recent 15m drop >= 0.8% or 1H drop >= 1.2% -> Activate 30m cooldown, force RISK_OFF
    - RISK_OFF: 1H Close < 1H EMA50 or 1H drop >= 0.5% or Macro Shock -> Stricter gates & 50% sizing
    - BULL_TREND: 1H Close >= EMA20 >= EMA50 (정배열) & 최근 하락 없음(drop_1h > -0.3%) & 12H 상승 유지
    - NORMAL: Healthy uptrend/stable state
    """
    if not candles_5m or len(candles_5m) < 3:
        return {"regime": "NORMAL", "reason": "BTC 데이터 부족", "macro_shock": False}

    cur_p = float(candles_5m[0].get("trade_price", 0.0))
    p_3 = float(candles_5m[min(len(candles_5m) - 1, 3)].get("trade_price", cur_p))
    recent_drop = (cur_p - p_3) / p_3 if p_3 > 0 else 0.0

    trough_price = min(float(c.get("low_price") or c.get("trade_price") or cur_p) for c in candles_5m[:min(len(candles_5m), 4)])

    if recent_drop <= -crash_threshold_pct:
        return {
            "regime": "CRASH",
            "drop_pct": round(recent_drop * 100.0, 2),
            "reason": f"BTC 15분 급락 경보 ({recent_drop*100.0:.2f}%)",
            "macro_shock": True,
            "shock_reason": f"BTC 15분 급락 ({recent_drop*100.0:.2f}%)",
            "trough_price": trough_price,
        }

    is_macro_shock = False
    shock_reason = ""
    if recent_drop <= -StrategyPolicy.MACRO_SHOCK_RECENT_DROP_PCT:
        is_macro_shock = True
        shock_reason = f"BTC 15분 단기 급락 ({recent_drop*100.0:.2f}%)"

    # 1H Check (긴급 1H 쇼크는 실시간 즉시 탐지, 비긴급 추세 판정은 확정 1H 봉 기준)
    if candles_1h and len(candles_1h) >= 20:
        live_prices_1h = [float(c.get("trade_price", 0.0)) for c in candles_1h]
        live_cur_1h = live_prices_1h[0]
        live_prev_1h = live_prices_1h[1]
        live_drop_1h = (live_cur_1h - live_prev_1h) / live_prev_1h if live_prev_1h > 0 else 0.0

        if live_drop_1h <= -StrategyPolicy.MACRO_SHOCK_1H_DROP_PCT:
            is_macro_shock = True
            shock_reason = f"BTC 1H 급락 ({live_drop_1h*100.0:.2f}%)"

        if is_macro_shock:
            return {
                "regime": "RISK_OFF",
                "drop_pct": round(min(recent_drop, live_drop_1h) * 100.0, 2),
                "reason": f"BTC 매크로 쇼크 ({shock_reason})",
                "macro_shock": True,
                "shock_reason": shock_reason,
                "trough_price": trough_price,
            }

        completed_1h = select_completed_candles(candles_1h, minimum_count=20)
        trend_candles_1h = completed_1h if completed_1h else candles_1h
        prices_1h = [float(c.get("trade_price", 0.0)) for c in trend_candles_1h]
        ema50_1h = calculate_ema(prices_1h, min(len(prices_1h), 50))
        ema20_1h = calculate_ema(prices_1h, min(len(prices_1h), 20))
        cur_1h = prices_1h[0]
        p_1h_prev = prices_1h[1] if len(prices_1h) >= 2 else cur_1h
        drop_1h = (cur_1h - p_1h_prev) / p_1h_prev if p_1h_prev > 0 else 0.0

        if cur_1h < ema50_1h or drop_1h <= -0.005:
            sub_reason = "1H 확정 EMA50 하회" if cur_1h < ema50_1h else f"1H 확정 {drop_1h*100.0:.1f}% 하락"
            return {
                "regime": "RISK_OFF",
                "drop_pct": round(drop_1h * 100.0, 2),
                "reason": f"BTC 약세/조정 ({sub_reason})",
                "macro_shock": False,
            }

        # BULL_TREND: 1H 확정 종가가 EMA20 및 EMA50 상단에 위치하고 정배열이며, 최근 1H 하락이 없고(-0.3% 이내), 12H 상승세 유지 시에만 허용
        lookback_12 = min(len(prices_1h) - 1, 12)
        p_1h_12 = prices_1h[lookback_12]
        gain_12h = (cur_1h - p_1h_12) / p_1h_12 if p_1h_12 > 0 else 0.0
        if cur_1h >= ema20_1h and ema20_1h >= ema50_1h and drop_1h > -0.003 and gain_12h > 0.005:
            return {
                "regime": "BULL_TREND",
                "drop_pct": round(recent_drop * 100.0, 2),
                "gain_12h_pct": round(gain_12h * 100.0, 2),
                "reason": f"BTC 강력 상승 추세 (1H 확정 EMA20/50 정배열, 12H {gain_12h*100.0:+.2f}%)",
                "macro_shock": False,
            }

    if is_macro_shock:
        return {
            "regime": "RISK_OFF",
            "drop_pct": round(recent_drop * 100.0, 2),
            "reason": f"BTC 매크로 쇼크 ({shock_reason})",
            "macro_shock": True,
            "shock_reason": shock_reason,
            "trough_price": trough_price,
        }

    return {"regime": "NORMAL", "drop_pct": round(recent_drop * 100.0, 2), "reason": "BTC 정상 안정세", "macro_shock": False}


def calculate_relative_strength(
    candles_asset: list[dict[str, Any]],
    candles_btc: list[dict[str, Any]],
    lookback_bars: int = 12,
) -> dict[str, Any]:
    """
    비트코인 대비 자산의 상대 강도(RS, Relative Strength) 산출
    - RS(%) = (자산 최근 N봉 변동률%) - (BTC 최근 N봉 변동률%)
    - 양수(+) : 비트코인 대비 초과 상승(독자 강세)
    - 음수(-) : 비트코인 대비 약세/언더퍼폼
    """
    if not candles_asset or not candles_btc or len(candles_asset) < 2 or len(candles_btc) < 2:
        return {"rs_pct": 0.0, "asset_chg_pct": 0.0, "btc_chg_pct": 0.0, "is_outlier": False, "desc": "RS 계산 데이터 부족"}

    n_asset = min(len(candles_asset) - 1, lookback_bars)
    n_btc = min(len(candles_btc) - 1, lookback_bars)

    p_asset_now = float(candles_asset[0].get("trade_price", 0.0))
    p_asset_past = float(candles_asset[n_asset].get("trade_price", p_asset_now))
    chg_asset = ((p_asset_now - p_asset_past) / p_asset_past * 100.0) if p_asset_past > 0 else 0.0

    p_btc_now = float(candles_btc[0].get("trade_price", 0.0))
    p_btc_past = float(candles_btc[n_btc].get("trade_price", p_btc_now))
    chg_btc = ((p_btc_now - p_btc_past) / p_btc_past * 100.0) if p_btc_past > 0 else 0.0

    rs_pct = chg_asset - chg_btc
    is_outlier = (rs_pct >= 1.5) and (chg_asset > 0.0)

    if rs_pct >= 2.0:
        desc = f"🔥 BTC 대비 압도적 독자 강세 (RS: +{rs_pct:.2f}% | 코인 {chg_asset:+.2f}% vs BTC {chg_btc:+.2f}%)"
    elif rs_pct >= 0.5:
        desc = f"🟢 BTC 대비 상대적 강세 (RS: +{rs_pct:.2f}% | 코인 {chg_asset:+.2f}% vs BTC {chg_btc:+.2f}%)"
    elif rs_pct <= -1.0:
        desc = f"🔴 BTC 대비 언더퍼폼/약세 (RS: {rs_pct:.2f}% | 코인 {chg_asset:+.2f}% vs BTC {chg_btc:+.2f}%)"
    else:
        desc = f"⚪ BTC와 유사/동조화 (RS: {rs_pct:+.2f}%)"

    return {
        "rs_pct": round(rs_pct, 2),
        "asset_chg_pct": round(chg_asset, 2),
        "btc_chg_pct": round(chg_btc, 2),
        "is_outlier": is_outlier,
        "desc": desc,
    }


def calculate_vwap(candles: list[dict[str, Any]]) -> dict[str, Any]:
    """Calculate Volume Weighted Average Price (VWAP) from recent candles."""
    if not candles:
        return {"vwap": 0.0, "disparity_pct": 0.0, "is_above": False}

    cum_pv = 0.0
    cum_vol = 0.0
    for c in candles[:min(len(candles), 30)]:
        h = float(c.get("high_price", 0.0))
        low_p = float(c.get("low_price", 0.0))
        close_p = float(c.get("trade_price", 0.0))
        vol = float(c.get("candle_acc_trade_volume", 0.0))
        typical_p = (h + low_p + close_p) / 3.0 if (h > 0 and low_p > 0 and close_p > 0) else close_p
        cum_pv += typical_p * vol
        cum_vol += vol

    current_price = float(candles[0].get("trade_price", 0.0))
    if cum_vol <= 0 or cum_pv <= 0:
        return {"vwap": current_price, "disparity_pct": 0.0, "is_above": True}

    vwap_val = cum_pv / cum_vol
    disparity_pct = ((current_price - vwap_val) / vwap_val * 100.0) if vwap_val > 0 else 0.0
    is_above = current_price >= (vwap_val * 0.998)

    return {
        "vwap": _round_indicator_value(vwap_val, current_price),
        "disparity_pct": round(disparity_pct, 2),
        "is_above": is_above,
    }


def calculate_macd_acceleration(
    prices: list[float], fast: int = 12, slow: int = 26, signal: int = 9
) -> dict[str, Any]:
    """Calculate MACD Histogram Slope & Momentum Acceleration."""
    if len(prices) < slow + signal + 3:
        macd_base = calculate_macd(prices, fast, slow, signal)
        return {
            "macd": macd_base.get("macd", 0.0),
            "signal": macd_base.get("signal", 0.0),
            "hist": macd_base.get("hist", 0.0),
            "slope": 0.0,
            "is_accelerating": False,
            "momentum_state": "NEUTRAL",
        }

    chronological = prices[::-1]
    ema_fast_series = calculate_ema_series(chronological, fast)
    ema_slow_series = calculate_ema_series(chronological, slow)

    macd_series = [f - s for f, s in zip(ema_fast_series, ema_slow_series)]
    signal_series = calculate_ema_series(macd_series, signal)

    hist_series = [m - s for m, s in zip(macd_series, signal_series)]
    hist_now = hist_series[-1]
    hist_prev1 = hist_series[-2] if len(hist_series) >= 2 else hist_now
    hist_prev2 = hist_series[-3] if len(hist_series) >= 3 else hist_prev1

    slope = hist_now - hist_prev1
    is_accelerating = (slope > 0) and (hist_now > hist_prev1 >= hist_prev2 or hist_now > 0)

    if hist_now > 0 and is_accelerating:
        state = "ACCELERATING_BULL"
    elif hist_now > 0 and not is_accelerating:
        state = "DECELERATING_BULL"
    elif is_accelerating:
        state = "RECOVERING"
    else:
        state = "BEARISH"

    ref_p = prices[0] if prices else 0.0
    return {
        "macd": _round_indicator_value(macd_series[-1], ref_p),
        "signal": _round_indicator_value(signal_series[-1], ref_p),
        "hist": _round_indicator_value(hist_now, ref_p),
        "slope": round(slope, 8),
        "is_accelerating": is_accelerating,
        "momentum_state": state,
    }


def calculate_composite_alpha_score(
    candles: list[dict[str, Any]],
    candles_1h: list[dict[str, Any]] | None = None,
    orderbook: dict[str, Any] | None = None,
    btc_regime: str = "NORMAL",
    market: str = "",
    exchange: str = "",
    is_night: bool | None = None,
) -> dict[str, Any]:
    """Calculate 7-Factor Composite Quantitative Alpha Score (0 ~ 100 points)."""
    if not candles or len(candles) < 20:
        return {"total_score": 0, "allow_buy": False, "factor_breakdown": {}, "reason": "데이터 부족"}

    prices = [float(c.get("trade_price", 0.0)) for c in candles]
    current = prices[0]

    # 1. MTF 1H 추세 (15점)
    score_mtf = 0
    mtf_reason = "1H 미제공"
    ema20_1h = 0.0
    if candles_1h and len(candles_1h) >= 20:
        prices_1h = [float(c.get("trade_price", 0.0)) for c in candles_1h]
        ema20_1h = calculate_ema(prices_1h, 20)
        mtf_threshold_ratio = StrategyPolicy.get_mtf_ema20_ratio(btc_regime)
        if prices_1h[0] >= ema20_1h:
            score_mtf = 15
            mtf_reason = "1H 정배열 강세"
        elif prices_1h[0] >= (ema20_1h * mtf_threshold_ratio):
            score_mtf = 10
            mtf_reason = "1H 지지/초기 반등권"
        else:
            # 1H 역배열 추락 종목은 0점으로 감점 강화 (역추세 휩소 손절 방어)
            score_mtf = 0
            mtf_reason = "1H 역배열 약세"
    else:
        score_mtf = 10

    # 2. VWAP 지지/돌파 및 단기 이격 점수 (15점)
    vwap_data = calculate_vwap(candles)
    if vwap_data["is_above"] and vwap_data["disparity_pct"] <= 2.5:
        score_vwap = 15  # VWAP 상단 안정적 지지 안착권
    elif vwap_data["is_above"] and vwap_data["disparity_pct"] <= 3.5:
        score_vwap = 10  # 완만한 이격
    else:
        score_vwap = 0   # 과도한 이격 과열 또는 VWAP 하회

    # 3. MACD 히스토그램 가속도 (15점)
    macd_acc = calculate_macd_acceleration(prices)
    if macd_acc["momentum_state"] == "ACCELERATING_BULL":
        score_macd = 15
    elif macd_acc["is_accelerating"]:
        score_macd = 12
    elif macd_acc["hist"] > 0:
        score_macd = 8
    else:
        score_macd = 0

    # 4. RSI 골든존 (15점) - 상승 초입(40~62) 집중 가산, 과매수(66 초과) 0점
    rsi_val = calculate_rsi(prices, 14)
    if 40.0 <= rsi_val <= 62.0:
        score_rsi = 15  # 최적의 상승 초입/눌림목 반등 구간
    elif (36.0 <= rsi_val < 40.0) or (62.0 < rsi_val <= 66.0):
        score_rsi = 10  # 경계 구간
    else:
        score_rsi = 0   # 과매수(>66) 또는 과매도 침체(<36)

    # 5. 볼린저 밴드 중심선 지지 및 안정적 밴드 내 상승 (15점)
    bb = calculate_bollinger_bands(prices, 20, 2.0)
    ma5 = sum(prices[:5]) / 5.0
    if ma5 >= (bb["middle"] * 0.998) and (0.30 <= bb["pct_b"] <= 0.72):
        score_bb = 15   # 밴드 중심선 상단 안착 및 여유 공간 확보 (초입)
    elif (0.20 <= bb["pct_b"] < 0.30) or (0.72 < bb["pct_b"] <= 0.78):
        score_bb = 10   # 밴드 하단 근접 또는 상단 근접
    else:
        score_bb = 0    # 밴드 상단 꼭대기(>0.78) 또는 하단 이탈(<0.20)

    # 6. 수급 / 체결강도 및 호가창 잔량비 (15점)
    score_orderflow = 10  # 호가 데이터가 없을 때의 중립 점수
    raw_ratio = 1.0
    smoothed_ratio = 1.0
    orderbook_sample_count = 0
    if orderbook:
        total_ask = float(orderbook.get("total_ask_size", 1.0))
        total_bid = float(orderbook.get("total_bid_size", 1.0))
        # 롤링 호가 잔량비 반영 (단일 스냅샷 왜곡 완충, 과제 E)
        raw_ratio = total_bid / total_ask if total_ask > 0 else 1.0
        tracker_key = build_orderbook_tracker_key(market, exchange)
        smoothed_ratio = global_orderbook_tracker.record_snapshot(tracker_key, total_bid, total_ask)
        orderbook_sample_count = global_orderbook_tracker.get_sample_count(tracker_key)
        effective_ratio = (raw_ratio * 0.5) + (smoothed_ratio * 0.5)
        # 관측 수가 적을수록 단일 호가창 이상치가 알파를 과대평가하지 않게 중립값으로 감쇠한다.
        min_samples = max(1, StrategyPolicy.ORDERBOOK_MIN_SAMPLES_CANDIDATE)
        confidence = min(1.0, orderbook_sample_count / min_samples)
        effective_ratio = 1.0 + ((effective_ratio - 1.0) * confidence)
        # 충분한 관측 전에는 매수 가산 또는 매도 감산을 확정하지 않고 중립 점수를 유지한다.
        if orderbook_sample_count < min_samples:
            score_orderflow = 10
        elif effective_ratio >= 1.4:
            score_orderflow = 15
        elif effective_ratio >= 1.0:
            score_orderflow = 10
        elif effective_ratio >= 0.8:
            score_orderflow = 7
        elif effective_ratio >= 0.6:
            score_orderflow = 5
        else:
            score_orderflow = 3

    # 7. 볼륨 스파이크 (10점)
    vols = [float(c.get("candle_acc_trade_volume", 0.0)) for c in candles]
    avg_vol_20 = (sum(vols[1:21]) / 20.0) if len(vols) >= 21 else (vols[0] if vols else 1.0)
    current_vol = vols[0] if vols else 0.0
    vol_ratio = (current_vol / avg_vol_20) if avg_vol_20 > 0 else 1.0
    if vol_ratio >= 2.0 and current >= float(candles[0].get("opening_price", current)):
        score_vol = 10
    elif vol_ratio >= 1.2:
        score_vol = 7
    else:
        score_vol = 4

    regime_upper = btc_regime.upper()
    night_active = is_night if is_night is not None else is_night_session()
    # 알파 계산 결과와 최종 진입 판정이 동일한 정책 기준을 참조한다.
    buy_threshold = get_alpha_buy_threshold(btc_regime, night_active)
    total_score = score_mtf + score_vwap + score_macd + score_rsi + score_bb + score_orderflow + score_vol

    # RISK_OFF 약세장에서는 MACD 가속도(slope > 0) 양수 필수 (NEUTRAL/NEGATIVE 차단)
    macd_slope = float(macd_acc.get("slope", 0.0) or 0.0)
    macd_pos = (macd_slope > 0)
    risk_off_macd_gate = True
    if regime_upper == "RISK_OFF":
        risk_off_macd_gate = macd_pos

    allow_buy = (total_score >= buy_threshold) and (regime_upper not in ("CRASH", "BEAR_VOLATILE")) and risk_off_macd_gate

    # 8. 비메이저 알트 극저변동성(hard_gate_atr) 판정을 위해 ATR/ATR%를 breakdown에 함께 기록한다.
    atr_data = calculate_atr(candles, 14)

    breakdown = {
        "mtf_score": score_mtf,
        "mtf_reason": mtf_reason,
        "vwap_score": score_vwap,
        "macd_score": score_macd,
        "macd_slope": macd_slope,
        "macd_is_accelerating": macd_acc.get("is_accelerating", False),
        "macd_momentum_state": macd_acc.get("momentum_state", "NEUTRAL"),
        "macd_acceleration_positive": macd_pos,
        "rsi_score": score_rsi,
        "bollinger_score": score_bb,
        "orderflow_score": score_orderflow,
        "volume_score": score_vol,
        "orderbook_raw_ratio": round(raw_ratio, 6),
        "orderbook_smoothed_ratio": round(smoothed_ratio, 6),
        "orderbook_sample_count": orderbook_sample_count,
        "atr": atr_data["atr"],
        "atr_pct": atr_data["atr_pct"],
        "is_night": night_active,
    }

    night_tag = " [🌙심야세션]" if night_active else ""
    return {
        "total_score": total_score,
        "allow_buy": allow_buy,
        "factor_breakdown": breakdown,
        "vwap": vwap_data["vwap"],
        "macd_state": macd_acc["momentum_state"],
        "macd_slope": macd_slope,
        "macd_is_accelerating": macd_acc.get("is_accelerating", False),
        "rsi": rsi_val,
        "pct_b": bb["pct_b"],
        "bb": bb,
        "ema20_1h": ema20_1h,
        "reason": f"알파 스코어 {total_score}/100점 ({'🟢 승인' if allow_buy else '⚪ 미달'}{night_tag}, 기준 {buy_threshold}점) | MTF:{score_mtf} VWAP:{score_vwap} MACD:{score_macd} RSI:{score_rsi} BB:{score_bb}",
    }


def calculate_adx(candles: list[dict[str, Any]], period: int = 14) -> dict[str, Any]:
    """Wilder RMA 기반 ADX / +DI / -DI를 계산한다 (candles는 최신순 index 0 = 최신)."""
    if not candles or period <= 0 or len(candles) < (period * 2) + 1:
        return {"adx": 0.0, "plus_di": 0.0, "minus_di": 0.0, "valid": False}

    chrono = list(reversed(candles))
    tr_list: list[float] = []
    plus_dm_list: list[float] = []
    minus_dm_list: list[float] = []
    for i in range(1, len(chrono)):
        h = float(chrono[i].get("high_price", 0.0) or 0.0)
        lo = float(chrono[i].get("low_price", 0.0) or 0.0)
        ph = float(chrono[i - 1].get("high_price", 0.0) or 0.0)
        plo = float(chrono[i - 1].get("low_price", 0.0) or 0.0)
        pc = float(chrono[i - 1].get("trade_price", 0.0) or 0.0)
        up_move = h - ph
        down_move = plo - lo
        plus_dm = up_move if (up_move > down_move and up_move > 0.0) else 0.0
        minus_dm = down_move if (down_move > up_move and down_move > 0.0) else 0.0
        tr = max(h - lo, abs(h - pc), abs(lo - pc))
        tr_list.append(tr)
        plus_dm_list.append(plus_dm)
        minus_dm_list.append(minus_dm)

    if len(tr_list) < period * 2:
        return {"adx": 0.0, "plus_di": 0.0, "minus_di": 0.0, "valid": False}

    sm_tr = sum(tr_list[:period])
    sm_plus = sum(plus_dm_list[:period])
    sm_minus = sum(minus_dm_list[:period])

    dx_values: list[float] = []
    last_plus_di = 0.0
    last_minus_di = 0.0
    for idx in range(period, len(tr_list)):
        if idx > period:
            sm_tr = sm_tr - (sm_tr / period) + tr_list[idx]
            sm_plus = sm_plus - (sm_plus / period) + plus_dm_list[idx]
            sm_minus = sm_minus - (sm_minus / period) + minus_dm_list[idx]
        if sm_tr > 0.0:
            last_plus_di = (sm_plus / sm_tr) * 100.0
            last_minus_di = (sm_minus / sm_tr) * 100.0
        else:
            last_plus_di = 0.0
            last_minus_di = 0.0
        di_sum = last_plus_di + last_minus_di
        dx = (abs(last_plus_di - last_minus_di) / di_sum * 100.0) if di_sum > 0.0 else 0.0
        dx_values.append(dx)

    if len(dx_values) < period:
        return {"adx": 0.0, "plus_di": round(last_plus_di, 2), "minus_di": round(last_minus_di, 2), "valid": False}

    adx_val = sum(dx_values[:period]) / period
    for dx_v in dx_values[period:]:
        adx_val = (adx_val * (period - 1) + dx_v) / period

    return {
        "adx": round(adx_val, 2),
        "plus_di": round(last_plus_di, 2),
        "minus_di": round(last_minus_di, 2),
        "valid": True,
    }


def calculate_rolling_relative_strength(
    candles_4h: list[dict[str, Any]] | None,
    btc_candles_4h: list[dict[str, Any]] | None = None,
    *,
    bars_24h: int = 6,
    bars_72h: int = 18,
    fallback_rs: float = 0.0,
) -> dict[str, Any]:
    """
    업비트 09:00 KST 일일 리셋 왜곡을 제거한 확정 4H 종가 기반 롤링 24H/72H BTC 대비 초과수익률(RS)을 계산한다.
    - 반환 단위는 소수 비율(예: +0.03 = +3.0%)이다.
    - BTC 4H 캔들 미제공 또는 표본 부족 시 fallback_rs(기존 당일/5m RS)로 안전 폴백한다.
    """
    c_coin = select_completed_candles(candles_4h or [], minimum_count=bars_24h + 1)
    c_btc = select_completed_candles(btc_candles_4h or [], minimum_count=bars_24h + 1)
    if not c_coin or not c_btc:
        fb = float(fallback_rs or 0.0)
        return {
            "rs_24h": round(fb, 6),
            "rs_72h": round(fb, 6),
            "composite_rs": round(fb, 6),
            "source": "FALLBACK",
        }

    def _window_return(candles_desc: list[dict[str, Any]], bars: int) -> float | None:
        if len(candles_desc) <= bars:
            return None
        cur_c = float(candles_desc[0].get("trade_price", 0.0) or 0.0)
        old_c = float(candles_desc[bars].get("trade_price", 0.0) or 0.0)
        if cur_c <= 0.0 or old_c <= 0.0:
            return None
        return (cur_c / old_c) - 1.0

    coin_24 = _window_return(c_coin, bars_24h)
    btc_24 = _window_return(c_btc, bars_24h)
    if coin_24 is None or btc_24 is None:
        fb = float(fallback_rs or 0.0)
        return {
            "rs_24h": round(fb, 6),
            "rs_72h": round(fb, 6),
            "composite_rs": round(fb, 6),
            "source": "FALLBACK",
        }

    rs_24h = coin_24 - btc_24
    coin_72 = _window_return(c_coin, bars_72h)
    btc_72 = _window_return(c_btc, bars_72h)
    if coin_72 is not None and btc_72 is not None:
        rs_72h = coin_72 - btc_72
        composite_rs = (0.4 * rs_24h) + (0.6 * rs_72h)
        source = "ROLLING_24H_72H"
    else:
        rs_72h = rs_24h
        composite_rs = rs_24h
        source = "ROLLING_24H"

    return {
        "rs_24h": round(rs_24h, 6),
        "rs_72h": round(rs_72h, 6),
        "composite_rs": round(composite_rs, 6),
        "source": source,
    }


def calculate_volume_zscore(candles: list[dict[str, Any]] | None, lookback: int = 20) -> float:
    """최신순 캔들의 직전 확정 거래대금(가격×거래량) Z-score를 산출한다."""
    if not candles or len(candles) < 5:
        return 0.0
    values = [
        float(c.get("trade_price", 0.0) or 0.0) * float(c.get("candle_acc_trade_volume", 0.0) or 0.0)
        for c in candles[: lookback + 1]
    ]
    current_val = values[0]
    baseline = values[1:]
    if len(baseline) < 3:
        return 0.0
    mean_v = sum(baseline) / len(baseline)
    variance = sum((v - mean_v) ** 2 for v in baseline) / len(baseline)
    std_v = math.sqrt(variance)
    if std_v <= 1e-9:
        return 0.0
    return round((current_val - mean_v) / std_v, 3)


def calculate_swing_dynamic_exit_plan(
    entry_price: float,
    candles_4h: list[dict[str, Any]] | None,
    market: str = "",
    *,
    enabled: bool = True,
) -> dict[str, Any]:
    """
    4H Wilder ATR 기반 스윙 동적 손절·R-배수 익절·샹들리에 트레일링 계획(SSOT).
    - stop_dist_pct = clamp(2.0 * ATR_4H%, min_sl, max_sl)
      (메이저 2.0%~3.5%, 알트 3.5%~6.5%)
    - 본전 트리거 +1.5R, 1차 익절 +2.0R(40%), 2차 익절 +3.5R(30%), 트레일링 개시 +2.0R / 드롭폭 2.0*ATR_4H%
    - enabled=False 또는 4H 확정봉 부족 시 기존 고정 스윙 정책으로 안전 폴백한다.
    """
    is_major = is_major_market(market)
    safe_entry = float(entry_price or 0.0)

    def _legacy_plan() -> dict[str, Any]:
        sl_pct = StrategyPolicy.SWING_STOP_LOSS_PCT
        tp1_pct = StrategyPolicy.SWING_MAJOR_PARTIAL_TP_1_PCT if is_major else StrategyPolicy.SWING_PARTIAL_TP_1_PCT
        tp2_pct = StrategyPolicy.SWING_MAJOR_PARTIAL_TP_2_PCT if is_major else StrategyPolicy.SWING_PARTIAL_TP_2_PCT
        be_trig = StrategyPolicy.get_auto_breakeven_trigger_pct(True, is_major)
        be_pre = StrategyPolicy.get_breakeven_stop_pct(True, is_major, tp_stage=0)
        be_post = StrategyPolicy.get_breakeven_stop_pct(True, is_major, tp_stage=1)
        trail_start = StrategyPolicy.SWING_MAJOR_TRAILING_START_PCT if is_major else StrategyPolicy.SWING_TRAILING_START_PCT
        trail_drop = StrategyPolicy.SWING_MAJOR_TRAILING_DROP_PCT if is_major else StrategyPolicy.SWING_TRAILING_DROP_PCT
        return {
            "is_dynamic": False,
            "is_major": is_major,
            "atr_4h_pct": 0.0,
            "stop_dist_pct": round(sl_pct, 6),
            "stop_loss": _round_indicator_value(safe_entry * (1.0 - sl_pct), safe_entry) if safe_entry > 0 else 0.0,
            "target_price": _round_indicator_value(safe_entry * (1.0 + tp2_pct), safe_entry) if safe_entry > 0 else 0.0,
            "tp1_pct": round(tp1_pct, 6),
            "tp2_pct": round(tp2_pct, 6),
            "breakeven_trigger_pct": round(be_trig, 6),
            "breakeven_stop_pre_tp1_pct": round(be_pre, 6),
            "breakeven_stop_post_tp1_pct": round(be_post, 6),
            "trailing_start_pct": round(trail_start, 6),
            "trailing_drop_pct": round(trail_drop, 6),
            "hard_stop_pct": round(StrategyPolicy.SWING_HARD_STOP_PCT, 6),
            "severe_drop_pct": round(StrategyPolicy.SWING_SEVERE_DROP_PCT, 6),
        }

    if not enabled or safe_entry <= 0:
        return _legacy_plan()

    completed_4h = select_completed_candles(candles_4h or [], minimum_count=15)
    if not completed_4h:
        return _legacy_plan()

    atr_4h = calculate_atr(completed_4h, period=14)
    atr_4h_pct_ratio = float(atr_4h.get("atr_pct", 0.0) or 0.0) / 100.0
    if not math.isfinite(atr_4h_pct_ratio) or atr_4h_pct_ratio <= 0.0:
        return _legacy_plan()

    min_sl = StrategyPolicy.SWING_MAJOR_MIN_SL_PCT if is_major else StrategyPolicy.SWING_ALT_MIN_SL_PCT
    max_sl = StrategyPolicy.SWING_MAJOR_MAX_SL_PCT if is_major else StrategyPolicy.SWING_ALT_MAX_SL_PCT
    raw_sl = atr_4h_pct_ratio * StrategyPolicy.SWING_ATR_SL_MULTIPLIER
    stop_dist_pct = max(min_sl, min(max_sl, raw_sl))

    tp1_pct = stop_dist_pct * StrategyPolicy.SWING_TP1_R_MULTIPLE
    tp2_pct = stop_dist_pct * StrategyPolicy.SWING_TP2_R_MULTIPLE
    be_trigger_pct = stop_dist_pct * StrategyPolicy.SWING_BREAKEVEN_R_MULTIPLE
    be_pre_pct = StrategyPolicy.SWING_MAJOR_BREAKEVEN_STOP_PCT if is_major else StrategyPolicy.SWING_ALT_AUTO_BREAKEVEN_STOP_PCT
    be_post_pct = max(0.008, stop_dist_pct * 0.5)

    min_drop = StrategyPolicy.SWING_MAJOR_TRAIL_MIN_DROP_PCT if is_major else StrategyPolicy.SWING_ALT_TRAIL_MIN_DROP_PCT
    max_drop = StrategyPolicy.SWING_MAJOR_TRAIL_MAX_DROP_PCT if is_major else StrategyPolicy.SWING_ALT_TRAIL_MAX_DROP_PCT
    trail_drop_pct = max(min_drop, min(max_drop, atr_4h_pct_ratio * StrategyPolicy.SWING_TRAIL_ATR_MULTIPLIER))
    trail_start_pct = stop_dist_pct * StrategyPolicy.SWING_TRAIL_START_R_MULTIPLE

    hard_stop_pct = min(0.095, max(stop_dist_pct * 1.45, stop_dist_pct + 0.020))
    severe_drop_pct = min(hard_stop_pct - 0.005, max(stop_dist_pct + 0.005, stop_dist_pct * 1.25))

    return {
        "is_dynamic": True,
        "is_major": is_major,
        "atr_4h_pct": round(atr_4h_pct_ratio * 100.0, 4),
        "stop_dist_pct": round(stop_dist_pct, 6),
        "stop_loss": _round_indicator_value(safe_entry * (1.0 - stop_dist_pct), safe_entry),
        "target_price": _round_indicator_value(safe_entry * (1.0 + tp2_pct), safe_entry),
        "tp1_pct": round(tp1_pct, 6),
        "tp2_pct": round(tp2_pct, 6),
        "breakeven_trigger_pct": round(be_trigger_pct, 6),
        "breakeven_stop_pre_tp1_pct": round(be_pre_pct, 6),
        "breakeven_stop_post_tp1_pct": round(be_post_pct, 6),
        "trailing_start_pct": round(trail_start_pct, 6),
        "trailing_drop_pct": round(trail_drop_pct, 6),
        "hard_stop_pct": round(hard_stop_pct, 6),
        "severe_drop_pct": round(severe_drop_pct, 6),
    }


def calculate_swing_alpha_score(
    candles: list[dict[str, Any]],
    candles_1h: list[dict[str, Any]] | None = None,
    candles_4h: list[dict[str, Any]] | None = None,
    btc_candles_4h: list[dict[str, Any]] | None = None,
    orderbook: dict[str, Any] | None = None,
    btc_regime: str = "NORMAL",
    market: str = "",
    exchange: str = "",
    relative_strength: float = 0.0,
    is_night: bool | None = None,
) -> dict[str, Any]:
    """
    스윙 전용 멀티타임프레임(4H/1H/5m) 복합 알파 스코어 (0~100점).
    - 1. 4H 구조 & 추세 강도 (30점): 4H EMA20/50 정배열·기울기 + 4H ADX
    - 2. 1H 눌림목 품질 (25점): 1H EMA20 대비 ATR 정규화 이격도 (건강한 눌림 최고점, 과열 추격 0점)
    - 3. 멀티데이 RS & 거래대금 확장 (25점): 롤링 24H/72H BTC 초과수익률 + 1H/4H 거래대금 Z-score
    - 4. 5m 미시 진입 타이밍 (20점): 급락 음봉·윗꼬리·과열·매도벽 회피
    """
    if not candles or len(candles) < 20:
        return {"total_score": 0, "allow_buy": False, "factor_breakdown": {}, "reason": "데이터 부족"}

    prices_5m = [float(c.get("trade_price", 0.0) or 0.0) for c in candles]
    current = prices_5m[0]
    rsi_5m = calculate_rsi(prices_5m, 14)
    bb_5m = calculate_bollinger_bands(prices_5m, 20, 2.0)
    vwap_5m = calculate_vwap(candles)
    macd_5m = calculate_macd_acceleration(prices_5m)
    atr_5m = calculate_atr(candles, 14)

    # 1. 4H 구조 & 추세 강도 (30점)
    completed_4h = select_completed_candles(candles_4h or [], minimum_count=20)
    score_4h_align = 0
    score_4h_adx = 0
    adx_4h = {"adx": 0.0, "plus_di": 0.0, "minus_di": 0.0, "valid": False}
    ema20_4h = 0.0
    ema50_4h = 0.0
    ema20_4h_slope_pct = 0.0
    if completed_4h:
        p4h = [float(c.get("trade_price", 0.0) or 0.0) for c in completed_4h]
        ema20_4h = calculate_ema(p4h, 20)
        ema50_4h = calculate_ema(p4h, min(len(p4h), 50))
        ema20_4h_prev = calculate_ema(p4h[1:], 20) if len(p4h) >= 21 else ema20_4h
        ema20_4h_slope_pct = ((ema20_4h - ema20_4h_prev) / ema20_4h_prev * 100.0) if ema20_4h_prev > 0 else 0.0
        if ema20_4h > ema50_4h and ema20_4h_slope_pct > 0.0 and current >= ema20_4h:
            score_4h_align = 15
        elif ema20_4h >= ema50_4h * 0.995 and current >= ema20_4h:
            score_4h_align = 10
        elif current >= ema20_4h:
            score_4h_align = 5

        adx_4h = calculate_adx(completed_4h, period=14)
        if adx_4h["valid"]:
            adx_v = float(adx_4h["adx"])
            plus_di = float(adx_4h["plus_di"])
            minus_di = float(adx_4h["minus_di"])
            if 20.0 <= adx_v <= 45.0 and plus_di > minus_di:
                score_4h_adx = 15
            elif (15.0 <= adx_v < 20.0 or adx_v > 45.0) and plus_di >= minus_di:
                score_4h_adx = 8
            elif plus_di >= minus_di:
                score_4h_adx = 4
            else:
                score_4h_adx = 0
        else:
            # 4H 캔들 이력이 ADX 최소봉(29봉) 미만일 때는 중립 기본값 부여
            score_4h_adx = 8
    score_4h_structure = score_4h_align + score_4h_adx

    # 2. 1H 눌림목 품질 (25점): ATR 정규화 이격도 (건강한 눌림 0.0~1.2 ATR 최고점, >3.0 ATR 과열 0점)
    score_1h_pullback = 0
    atr_norm_dist_1h = 0.0
    ema20_1h = 0.0
    mtf_reason = "1H 미제공"
    if candles_1h and len(candles_1h) >= 20:
        p1h = [float(c.get("trade_price", 0.0) or 0.0) for c in candles_1h]
        ema20_1h = calculate_ema(p1h, 20)
        atr_1h_val = float(calculate_atr(candles_1h, period=14).get("atr", 0.0) or 0.0)
        if atr_1h_val > 0.0 and ema20_1h > 0.0:
            atr_norm_dist_1h = (current - ema20_1h) / atr_1h_val
            if 0.0 <= atr_norm_dist_1h <= 1.2:
                score_1h_pullback = 25
                mtf_reason = f"1H 최적 눌림({atr_norm_dist_1h:+.2f} ATR)"
            elif (-0.3 <= atr_norm_dist_1h < 0.0) or (1.2 < atr_norm_dist_1h <= 2.0):
                score_1h_pullback = 15
                mtf_reason = f"1H 완만 지지/확장({atr_norm_dist_1h:+.2f} ATR)"
            elif 2.0 < atr_norm_dist_1h <= 3.0:
                score_1h_pullback = 6
                mtf_reason = f"1H 단기 확장 주의({atr_norm_dist_1h:+.2f} ATR)"
            else:
                score_1h_pullback = 0
                mtf_reason = f"1H 과열/이탈({atr_norm_dist_1h:+.2f} ATR)"
        else:
            score_1h_pullback = 10
            mtf_reason = "1H ATR 부족(중립)"
    else:
        score_1h_pullback = 10

    # 3. 멀티데이 RS & 거래대금 확장 (25점)
    rs_info = calculate_rolling_relative_strength(
        candles_4h=candles_4h,
        btc_candles_4h=btc_candles_4h,
        fallback_rs=relative_strength,
    )
    comp_rs = float(rs_info["composite_rs"])
    if comp_rs >= 0.03:
        score_rs = 15
    elif comp_rs >= 0.01:
        score_rs = 12
    elif comp_rs >= 0.0:
        score_rs = 8
    elif comp_rs >= -0.02:
        score_rs = 4
    else:
        score_rs = 0

    vol_source = candles_1h if (candles_1h and len(candles_1h) >= 10) else (completed_4h or candles)
    vol_zscore = calculate_volume_zscore(vol_source, lookback=20)
    if 0.5 <= vol_zscore <= 2.5:
        score_vol_z = 10
    elif vol_zscore > 2.5:
        score_vol_z = 6
    elif -0.3 <= vol_zscore < 0.5:
        score_vol_z = 5
    else:
        score_vol_z = 2
    score_rs_and_vol = score_rs + score_vol_z

    # 4. 5m 미시 타이밍 (20점): 악조건(급락 음봉·윗꼬리·단기과열·매도벽) 회피 전용
    open_0 = float(candles[0].get("opening_price", current) or current)
    high_0 = float(candles[0].get("high_price", current) or current)
    low_0 = float(candles[0].get("low_price", current) or current)
    candle_rng = max(0.0, high_0 - low_0)
    upper_shadow = (high_0 - max(open_0, current)) / candle_rng if candle_rng > 0 else 0.0
    not_dumping = current >= (open_0 * 0.992)
    not_overheated = (rsi_5m <= StrategyPolicy.SWING_MAX_RSI) and (bb_5m["pct_b"] <= StrategyPolicy.SWING_MAX_PCT_B)
    shadow_ok = upper_shadow <= StrategyPolicy.MAX_UPPER_SHADOW_RATIO
    if not_dumping and not_overheated and shadow_ok:
        score_micro_candle = 12
    elif not_dumping and shadow_ok:
        score_micro_candle = 6
    else:
        score_micro_candle = 0

    score_orderflow = 5
    raw_ratio = 1.0
    smoothed_ratio = 1.0
    orderbook_sample_count = 0
    if orderbook:
        total_ask = float(orderbook.get("total_ask_size", 1.0) or 1.0)
        total_bid = float(orderbook.get("total_bid_size", 1.0) or 1.0)
        raw_ratio = total_bid / total_ask if total_ask > 0 else 1.0
        tracker_key = build_orderbook_tracker_key(market, exchange)
        smoothed_ratio = global_orderbook_tracker.record_snapshot(tracker_key, total_bid, total_ask)
        orderbook_sample_count = global_orderbook_tracker.get_sample_count(tracker_key)
        effective_ratio = (raw_ratio * 0.5) + (smoothed_ratio * 0.5)
        min_ob = StrategyPolicy.get_min_orderbook_ratio(btc_regime)
        if effective_ratio >= max(min_ob, 1.2):
            score_orderflow = 8
        elif effective_ratio >= min_ob:
            score_orderflow = 6
        elif effective_ratio >= 0.8:
            score_orderflow = 3
        else:
            score_orderflow = 0
    score_5m_timing = score_micro_candle + score_orderflow

    total_score = score_4h_structure + score_1h_pullback + score_rs_and_vol + score_5m_timing
    regime_upper = str(btc_regime or "NORMAL").upper()
    night_active = is_night if is_night is not None else is_night_session()
    buy_threshold = (
        StrategyPolicy.SWING_MTF_MIN_ALPHA_SCORE_RISK_OFF
        if regime_upper == "RISK_OFF"
        else StrategyPolicy.SWING_MTF_MIN_ALPHA_SCORE
    )
    allow_buy = (total_score >= buy_threshold) and (regime_upper not in ("CRASH", "BEAR_VOLATILE"))
    macd_slope = float(macd_5m.get("slope", 0.0) or 0.0)

    breakdown = {
        "score_model": "SWING_MTF",
        "swing_4h_structure_score": score_4h_structure,
        "swing_4h_align_score": score_4h_align,
        "swing_4h_adx_score": score_4h_adx,
        "adx_4h": adx_4h["adx"],
        "plus_di_4h": adx_4h["plus_di"],
        "minus_di_4h": adx_4h["minus_di"],
        "ema20_4h": _round_indicator_value(ema20_4h, current) if ema20_4h > 0 else 0.0,
        "ema50_4h": _round_indicator_value(ema50_4h, current) if ema50_4h > 0 else 0.0,
        "ema20_4h_slope_pct": round(ema20_4h_slope_pct, 4),
        "swing_1h_pullback_score": score_1h_pullback,
        "atr_norm_dist_1h": round(atr_norm_dist_1h, 3),
        "swing_rs_vol_score": score_rs_and_vol,
        "rolling_rs_24h": rs_info["rs_24h"],
        "rolling_rs_72h": rs_info["rs_72h"],
        "rolling_rs_composite": rs_info["composite_rs"],
        "rolling_rs_source": rs_info["source"],
        "volume_zscore": vol_zscore,
        "swing_5m_timing_score": score_5m_timing,
        "mtf_score": score_1h_pullback,
        "mtf_reason": mtf_reason,
        "orderflow_score": score_orderflow,
        "orderbook_raw_ratio": round(raw_ratio, 6),
        "orderbook_smoothed_ratio": round(smoothed_ratio, 6),
        "orderbook_sample_count": orderbook_sample_count,
        "macd_slope": macd_slope,
        "macd_is_accelerating": macd_5m.get("is_accelerating", False),
        "macd_momentum_state": macd_5m.get("momentum_state", "NEUTRAL"),
        "macd_acceleration_positive": macd_slope > 0.0,
        "atr": atr_5m["atr"],
        "atr_pct": atr_5m["atr_pct"],
        "is_night": night_active,
    }

    return {
        "total_score": total_score,
        "allow_buy": allow_buy,
        "factor_breakdown": breakdown,
        "vwap": vwap_5m["vwap"],
        "macd_state": macd_5m.get("momentum_state", "NEUTRAL"),
        "macd_slope": macd_slope,
        "macd_is_accelerating": macd_5m.get("is_accelerating", False),
        "rsi": rsi_5m,
        "pct_b": bb_5m["pct_b"],
        "bb": bb_5m,
        "ema20_1h": ema20_1h,
        "reason": f"스윙MTF알파 {total_score}/100점 (기준 {buy_threshold}점 | 4H:{score_4h_structure}/30 1H눌림:{score_1h_pullback}/25 RS·수급:{score_rs_and_vol}/25 5m:{score_5m_timing}/20)",
    }


def calculate_market_breadth(
    tickers: list[dict[str, Any]] | None,
    *,
    candles_1h_map: dict[str, list[dict[str, Any]]] | None = None,
    btc_change_rate: float | None = None,
) -> dict[str, Any]:
    """
    업비트 전체 KRW 티커 기반 시장 폭(Market Breadth) 지표를 산출한다(추가 API 호출 0회).
    - ALT_SEASON: 상승 비율 >= 60% AND 상위 20종목 평균 RS >= +0.8%
    - BTC_DOMINANCE: BTC 상승(+0.5%+) AND 상승 비율 < 42% AND 상위 20 평균 RS <= -1.0% (알트 비중 0.75배)
    - BROAD_WEAKNESS: 상승 비율 <= 30% AND 상위 20 평균 RS <= -1.5% (NORMAL -> RISK_OFF 격상)
    - NEUTRAL: 그 외 정상
    """
    stable_markets = {"KRW-USDT", "KRW-USDC", "KRW-DAI", "KRW-TUSD", "KRW-BUSD"}
    valid: list[dict[str, Any]] = []
    btc_chg = btc_change_rate
    for t in tickers or []:
        if not isinstance(t, dict):
            continue
        m = str(t.get("market", "")).upper()
        if not m.startswith("KRW-") or m in stable_markets:
            continue
        try:
            chg = float(t.get("signed_change_rate", t.get("change_rate", 0.0)) or 0.0)
            val24 = float(t.get("acc_trade_price_24h", t.get("acc_trade_value_24h", 0.0)) or 0.0)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(chg) or not math.isfinite(val24):
            continue
        if m == "KRW-BTC" and btc_chg is None:
            btc_chg = chg
        valid.append({"market": m, "chg": chg, "val24": val24})

    if len(valid) < 5:
        return {
            "breadth_regime": "NEUTRAL",
            "sample_count": len(valid),
            "advancing_ratio": 0.5,
            "top20_advancing_ratio": 0.5,
            "top20_avg_rs": 0.0,
            "above_1h_ema20_ratio": None,
            "btc_change_rate": float(btc_chg or 0.0),
            "alt_alloc_multiplier": 1.0,
            "reason": "시장 폭 표본 부족(NEUTRAL 유지)",
        }

    eff_btc_chg = float(btc_chg or 0.0)
    advancing = sum(1 for item in valid if item["chg"] > 0.0)
    adv_ratio = advancing / len(valid)

    top20 = sorted(valid, key=lambda x: x["val24"], reverse=True)[:20]
    top20_adv_ratio = sum(1 for item in top20 if item["chg"] > 0.0) / len(top20)
    top20_avg_rs = sum(item["chg"] - eff_btc_chg for item in top20) / len(top20)

    above_ema_ratio: float | None = None
    if isinstance(candles_1h_map, dict) and candles_1h_map:
        checked = 0
        above_cnt = 0
        for mk, c_list in candles_1h_map.items():
            comp = select_completed_candles(c_list or [], minimum_count=20)
            if not comp:
                continue
            closes = [float(c.get("trade_price", 0.0) or 0.0) for c in comp]
            ema20 = calculate_ema(closes, 20)
            if ema20 > 0 and closes[0] > 0:
                checked += 1
                if closes[0] >= ema20:
                    above_cnt += 1
        if checked >= 3:
            above_ema_ratio = round(above_cnt / checked, 4)

    alt_mult = 1.0
    if adv_ratio >= 0.60 and top20_avg_rs >= 0.008:
        b_regime = "ALT_SEASON"
        b_reason = f"알트 확산 강세(상승비율 {adv_ratio*100:.1f}%, 상위20 RS {top20_avg_rs*100:+.2f}%)"
    elif eff_btc_chg >= 0.005 and adv_ratio < 0.42 and top20_avg_rs <= -0.010:
        b_regime = "BTC_DOMINANCE"
        alt_mult = 0.75
        b_reason = f"BTC 독주(BTC {eff_btc_chg*100:+.2f}%, 상승비율 {adv_ratio*100:.1f}%, 상위20 RS {top20_avg_rs*100:+.2f}%)"
    elif adv_ratio <= 0.30 and top20_avg_rs <= -0.015:
        b_regime = "BROAD_WEAKNESS"
        alt_mult = 0.75
        b_reason = f"시장 전면 약세(상승비율 {adv_ratio*100:.1f}%, 상위20 RS {top20_avg_rs*100:+.2f}%)"
    else:
        b_regime = "NEUTRAL"
        b_reason = f"중립 시장 폭(상승비율 {adv_ratio*100:.1f}%, 상위20 RS {top20_avg_rs*100:+.2f}%)"

    return {
        "breadth_regime": b_regime,
        "sample_count": len(valid),
        "advancing_ratio": round(adv_ratio, 4),
        "top20_advancing_ratio": round(top20_adv_ratio, 4),
        "top20_avg_rs": round(top20_avg_rs, 6),
        "above_1h_ema20_ratio": above_ema_ratio,
        "btc_change_rate": round(eff_btc_chg, 6),
        "alt_alloc_multiplier": alt_mult,
        "reason": b_reason,
    }


def calculate_btc_beta_72h(
    coin_candles_4h: list[dict[str, Any]] | None,
    btc_candles_4h: list[dict[str, Any]] | None,
    market: str = "",
    *,
    bars: int = 18,
) -> float:
    """
    확정 4H 캔들 기준 최근 72H(18개 수익률) 종목별 BTC 베타를 산출한다.
    - KRW-BTC는 1.0 고정.
    - 표본 부족 또는 BTC 분산 극소 시 보수적 기본값(메이저 1.0, 알트 1.25)으로 폴백한다.
    - 결과는 [PORTFOLIO_BETA_MIN(0.3), PORTFOLIO_BETA_MAX(2.5)]로 클램핑한다.
    """
    m_upper = str(market or "").upper()
    if m_upper == "KRW-BTC":
        return 1.0
    fallback = (
        StrategyPolicy.PORTFOLIO_DEFAULT_BETA_MAJOR
        if is_major_market(m_upper)
        else StrategyPolicy.PORTFOLIO_DEFAULT_BETA_ALT
    )
    c_coin = select_completed_candles(coin_candles_4h or [], minimum_count=bars + 1)
    c_btc = select_completed_candles(btc_candles_4h or [], minimum_count=bars + 1)
    if not c_coin or not c_btc:
        return fallback

    n = min(len(c_coin), len(c_btc), bars + 1)
    if n < 8:
        return fallback

    coin_closes = [float(c.get("trade_price", 0.0) or 0.0) for c in reversed(c_coin[:n])]
    btc_closes = [float(c.get("trade_price", 0.0) or 0.0) for c in reversed(c_btc[:n])]
    r_coin: list[float] = []
    r_btc: list[float] = []
    for i in range(1, n):
        if coin_closes[i - 1] > 0 and btc_closes[i - 1] > 0 and coin_closes[i] > 0 and btc_closes[i] > 0:
            r_coin.append((coin_closes[i] / coin_closes[i - 1]) - 1.0)
            r_btc.append((btc_closes[i] / btc_closes[i - 1]) - 1.0)
    if len(r_btc) < 6:
        return fallback

    mean_btc = sum(r_btc) / len(r_btc)
    mean_coin = sum(r_coin) / len(r_coin)
    var_btc = sum((x - mean_btc) ** 2 for x in r_btc) / len(r_btc)
    if var_btc <= 1e-10:
        return fallback
    cov = sum((rc - mean_coin) * (rb - mean_btc) for rc, rb in zip(r_coin, r_btc)) / len(r_btc)
    beta = cov / var_btc
    if not math.isfinite(beta):
        return fallback
    return round(max(StrategyPolicy.PORTFOLIO_BETA_MIN, min(StrategyPolicy.PORTFOLIO_BETA_MAX, beta)), 3)


def calculate_portfolio_effective_btc_beta(
    held_valuations: dict[str, float],
    total_equity: float,
    candles_4h_map: dict[str, list[dict[str, Any]]] | None,
    btc_candles_4h: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """보유 포지션들의 가중 합계 유효 BTC 베타 및 신규 진입 잔여 헤드룸을 계산한다."""
    max_beta = StrategyPolicy.get_portfolio_max_btc_beta()
    if total_equity <= 0 or not held_valuations:
        return {
            "effective_beta": 0.0,
            "max_beta": max_beta,
            "headroom": max_beta,
            "position_betas": {},
        }
    c_map = candles_4h_map or {}
    position_betas: dict[str, float] = {}
    eff_beta = 0.0
    for market, val in held_valuations.items():
        if val <= 0:
            continue
        m_upper = market.upper()
        beta = calculate_btc_beta_72h(c_map.get(m_upper) or c_map.get(market), btc_candles_4h, market=m_upper)
        position_betas[m_upper] = beta
        eff_beta += (float(val) / float(total_equity)) * beta
    eff_beta = round(eff_beta, 4)
    return {
        "effective_beta": eff_beta,
        "max_beta": max_beta,
        "headroom": round(max(0.0, max_beta - eff_beta), 4),
        "position_betas": position_betas,
    }


def classify_swing_entry_style(
    atr_norm_dist_1h: float,
    pct_b_5m: float,
    distance_below_recent_high: float,
) -> str:
    """
    스윙 진입을 눌림목 지지(PULLBACK_SUPPORT)와 돌파/확장 추격(BREAKOUT_CHASE)으로 분류한다.
    - 18~05h 미국장 변동성 구간에서 건강한 눌림목은 정상 허용하고 추격만 허들·비중을 강화한다.
    """
    is_support_pullback = (
        atr_norm_dist_1h <= StrategyPolicy.SWING_PULLBACK_SUPPORT_MAX_ATR_DIST
        and pct_b_5m <= StrategyPolicy.SWING_PULLBACK_SUPPORT_MAX_PCT_B
        and distance_below_recent_high >= StrategyPolicy.SWING_PULLBACK_SUPPORT_MIN_DROP_FROM_HIGH
    )
    return "PULLBACK_SUPPORT" if is_support_pullback else "BREAKOUT_CHASE"


def calculate_new_listing_alpha_score(
    candles: list[dict[str, Any]],
    orderbook: dict[str, Any] | None = None,
    relative_strength: float = 0.0,
) -> dict[str, Any]:
    """신규상장 단타용 축소 알파 점수(5분봉 5개 이상)를 계산한다."""
    min_count = StrategyPolicy.NEW_LISTING_MIN_5M_COMPLETED
    if not candles or len(candles) < min_count:
        return {"total_score": 0, "factor_breakdown": {}, "reason": "신규상장 5분봉 부족"}

    prices = [float(c.get("trade_price", 0.0)) for c in candles]
    rsi = calculate_rsi(prices)
    vols = [float(c.get("candle_acc_trade_volume", 0.0) or 0.0) for c in candles]
    average_volume = (sum(vols[1:]) / len(vols[1:])) if len(vols) > 1 else 0.0
    current_volume = vols[0] if vols else 0.0
    volume_ratio = (current_volume / average_volume) if average_volume > 0 else 0.0

    score_volume = 25 if volume_ratio >= StrategyPolicy.NEW_LISTING_VOLUME_RATIO_MIN else 8
    score_rsi = (
        25
        if StrategyPolicy.NEW_LISTING_RSI_MIN <= rsi <= StrategyPolicy.NEW_LISTING_RSI_MAX
        else 5
    )
    score_rs = min(25, max(0, int(relative_strength * 1000)))
    score_orderflow = 10
    if orderbook:
        total_ask = float(orderbook.get("total_ask_size", 1.0) or 1.0)
        total_bid = float(orderbook.get("total_bid_size", 1.0) or 1.0)
        bid_ask_ratio = total_bid / total_ask if total_ask > 0 else 1.0
        if bid_ask_ratio >= 1.2:
            score_orderflow = 20
        elif bid_ask_ratio < 0.7:
            score_orderflow = 3

    total_score = score_volume + score_rsi + score_rs + score_orderflow
    return {
        "total_score": total_score,
        "factor_breakdown": {
            "volume_score": score_volume,
            "rsi_score": score_rsi,
            "rs_score": score_rs,
            "orderflow_score": score_orderflow,
            "volume_ratio": round(volume_ratio, 3),
            "rsi": rsi,
            "relative_strength": round(relative_strength, 4),
        },
        "reason": (
            f"신규상장 알파 {total_score}점 "
            f"(거래량 {volume_ratio:.2f}x, RSI {rsi:.1f}, RS {relative_strength * 100:.2f}%)"
        ),
    }


def new_listing_entry_signal(
    candles: list[dict[str, Any]],
    btc_regime: str = "NORMAL",
    orderbook: dict[str, Any] | None = None,
    market: str = "",
    relative_strength: float = 0.0,
    is_night: bool | None = None,
) -> dict[str, Any]:
    """4H/1H 이력이 부족한 신규상장 종목 전용 5분봉 돌파 진입 신호."""
    min_count = StrategyPolicy.NEW_LISTING_MIN_5M_COMPLETED
    if len(candles) < min_count:
        return {"allow_buy": False, "reason": "신규상장 5분 확정봉 부족"}

    current = float(candles[0].get("trade_price", 0.0) or 0.0)
    if current < StrategyPolicy.MIN_ASSET_PRICE_KRW:
        return {
            "allow_buy": False,
            "reason": f"유효하지 않은 가격 차단 (현재가 {current:,.4f}원)",
        }

    regime_upper = str(btc_regime or "NORMAL").upper()
    if regime_upper in ("CRASH", "BEAR_VOLATILE"):
        return {"allow_buy": False, "reason": f"신규상장 진입 불가 BTC 레짐({btc_regime})"}

    night_active = is_night if is_night is not None else is_night_session()
    alpha_res = calculate_new_listing_alpha_score(
        candles=candles,
        orderbook=orderbook,
        relative_strength=relative_strength,
    )
    total_score = int(alpha_res.get("total_score", 0) or 0)
    alpha_threshold = get_new_listing_alpha_threshold(btc_regime, night_active)

    prices = [float(c.get("trade_price", 0.0)) for c in candles]
    rsi = calculate_rsi(prices)
    lookback = StrategyPolicy.NEW_LISTING_BREAKOUT_LOOKBACK_BARS
    previous_candles = candles[1:lookback + 1]
    previous_high = max(
        (float(c.get("high_price", c.get("trade_price", 0.0)) or 0.0) for c in previous_candles),
        default=0.0,
    )
    vols = [float(c.get("candle_acc_trade_volume", 0.0) or 0.0) for c in candles]
    average_volume = (sum(vols[1:]) / len(vols[1:])) if len(vols) > 1 else 0.0
    current_volume = vols[0] if vols else 0.0
    current_open = float(candles[0].get("opening_price", current) or current)
    volume_confirmed = (
        average_volume > 0
        and current_volume >= average_volume * StrategyPolicy.NEW_LISTING_VOLUME_RATIO_MIN
    )
    price_breakout = previous_high > 0 and current > previous_high
    bullish_candle = current >= current_open
    rsi_passed = StrategyPolicy.NEW_LISTING_RSI_MIN <= rsi <= StrategyPolicy.NEW_LISTING_RSI_MAX
    rs_passed = relative_strength >= StrategyPolicy.NEW_LISTING_MIN_RS

    breakout_passed = price_breakout and volume_confirmed and bullish_candle and rsi_passed and rs_passed
    allowed = breakout_passed and total_score >= alpha_threshold
    breakout_reason = (
        f"직전 {lookback}봉 고점 돌파={'통과' if price_breakout else '차단'}, "
        f"거래량배수={(current_volume / average_volume) if average_volume > 0 else 0.0:.2f}, "
        f"양봉={'통과' if bullish_candle else '차단'}, "
        f"RSI={'통과' if rsi_passed else '차단'}, "
        f"RS={'통과' if rs_passed else '차단'}"
    )
    target_price = round(current * (1.0 + StrategyPolicy.NEW_LISTING_TARGET_PCT), 4 if current < 1.0 else 2)
    stop_loss = round(current * (1.0 - StrategyPolicy.NEW_LISTING_STOP_LOSS_PCT), 4 if current < 1.0 else 2)
    reason = (
        f"신규상장 5분 돌파 {breakout_reason}, "
        f"알파 {total_score}/{alpha_threshold}점"
    )
    return {
        "allow_buy": allowed,
        "reason": reason,
        "entry_price": current,
        "target_price": target_price,
        "stop_loss": stop_loss,
        "atr": 0.0,
        "atr_pct": 0.0,
        "rsi": rsi,
        "alpha_score": total_score,
        "entry_type": "NEW_LISTING",
        "factor_breakdown": alpha_res.get("factor_breakdown", {}),
        "checklist_details": {
            "alpha_score": total_score,
            "alpha_threshold": alpha_threshold,
            "entry_type": "NEW_LISTING",
            "new_listing_breakout": {"pass": breakout_passed, "detail": breakout_reason},
            "factor_breakdown": alpha_res.get("factor_breakdown", {}),
        },
        "strategy_snapshot": {
            "entry_btc_regime": btc_regime,
            "entry_type": "NEW_LISTING",
            "alpha_score": total_score,
            "factor_breakdown": dict(alpha_res.get("factor_breakdown", {})),
            "entry_reason": reason,
            "target_price": target_price,
            "stop_loss": stop_loss,
        },
    }


def entry_signal(
    candles: list[dict[str, Any]],
    candles_1h: list[dict[str, Any]] | None = None,
    btc_regime: str = "NORMAL",
    orderbook: dict[str, Any] | None = None,
    market: str = "",
    exchange: str = "",
    entry_type: str = "CONFIRMED",
    is_night: bool | None = None,
    relative_strength: float = 0.0,
    candles_4h: list[dict[str, Any]] | None = None,
    btc_candles_4h: list[dict[str, Any]] | None = None,
    eval_dt: datetime | None = None,
) -> dict[str, Any]:
    """
    결정론적 퀀트 진입 신호 생성기 (Deterministic Entry Engine)
    - StrategyPolicy 단일 진실 공급원(SSOT) 100% 참조
    - 하드 안전 게이트(Hard Safety Gates): 극초과열, 볼린저 이탈, 역배열 차단 (알파 점수로 우회 불가)
    - 7대 팩터 복합 알파 소프트 스코어 결합
    - ATR 기반 동적 목표가/손절가 일원화 산출
    """
    if (entry_type or "CONFIRMED").upper() == "NEW_LISTING":
        return new_listing_entry_signal(
            candles=candles,
            btc_regime=btc_regime,
            orderbook=orderbook,
            market=market,
            relative_strength=relative_strength,
            is_night=is_night,
        )

    if len(candles) < 25:
        return {"allow_buy": False, "reason": "캔들 데이터 부족"}

    prices = [float(c.get("trade_price", 0.0)) for c in candles]
    cur_check = prices[0] if prices else 0.0
    if cur_check < StrategyPolicy.MIN_ASSET_PRICE_KRW:
        return {
            "allow_buy": False,
            "reason": f"유효하지 않은 가격 차단 (현재가 {cur_check:,.4f}원 < {StrategyPolicy.MIN_ASSET_PRICE_KRW:,.4f}원)",
        }

    regime_upper = btc_regime.upper()
    if regime_upper in ("CRASH", "BEAR_VOLATILE"):
        return {"allow_buy": False, "reason": f"BTC 시장 레짐 경보 ({btc_regime})"}

    # 한 번 확정한 심야 상태를 점수 계산과 최종 주문 게이트에 함께 전달한다 (백테스트는 eval_dt로 벽시계 의존 차단).
    night_active = is_night if is_night is not None else is_night_session(eval_dt)
    normalized_entry_type_pre = (entry_type or "CONFIRMED").upper()
    use_swing_mtf_alpha = (
        normalized_entry_type_pre == "SWING"
        and StrategyPolicy.is_swing_mtf_alpha_enabled(exchange)
        and bool(select_completed_candles(candles_4h or [], minimum_count=20))
    )
    if use_swing_mtf_alpha:
        alpha_res = calculate_swing_alpha_score(
            candles=candles,
            candles_1h=candles_1h,
            candles_4h=candles_4h,
            btc_candles_4h=btc_candles_4h,
            orderbook=orderbook,
            btc_regime=btc_regime,
            market=market,
            exchange=exchange,
            relative_strength=relative_strength,
            is_night=night_active,
        )
    else:
        alpha_res = calculate_composite_alpha_score(
            candles=candles,
            candles_1h=candles_1h,
            orderbook=orderbook,
            btc_regime=btc_regime,
            market=market,
            exchange=exchange,
            is_night=night_active,
        )

    current = cur_check
    ma5 = sum(prices[:5]) / 5.0
    bands = alpha_res.get("bb") or calculate_bollinger_bands(prices, period=20)
    ma20 = bands["middle"]
    pct_b = bands["pct_b"]
    rsi = float(alpha_res.get("rsi") if alpha_res.get("rsi") is not None else calculate_rsi(prices))

    # 1. 1시간봉 MTF 추세 필터
    mtf_allowed = True
    mtf_reason = "1H MTF 미제공"
    if candles_1h and len(candles_1h) >= 20:
        current_1h = float(candles_1h[0].get("trade_price", 0.0) or 0.0)
        cached_ema20 = float(alpha_res.get("ema20_1h") or 0.0)
        if cached_ema20 > 0:
            ema20_1h = cached_ema20
        else:
            prices_1h = [float(c.get("trade_price", 0.0)) for c in candles_1h]
            ema20_1h = calculate_ema(prices_1h, 20)
        # 알트코인 독립 매수: 레짐별 1H EMA20 지지선 기준을 StrategyPolicy SSOT(정상장 0.980, 약세장 0.990)로 적용
        mtf_ratio = StrategyPolicy.get_mtf_ema20_ratio(btc_regime)
        mtf_allowed = current_1h >= (ema20_1h * mtf_ratio)
        mtf_reason = f"1H {current_1h:.1f} {'>=' if mtf_allowed else '<'} EMA20 {ema20_1h:.1f} (기준 {mtf_ratio:.3f})"

    # 2. [과제 B] 하드 안전 게이트 (Hard Safety Gates - 알파 점수로 우회 불가)
    total_score = int(alpha_res.get("total_score", 0) or 0)
    alloc_multiplier = 1.0
    hard_gate_btc = regime_upper not in ("CRASH", "BEAR_VOLATILE")
    hard_gate_mtf = mtf_allowed
    # 알트코인 독립 매수: RSI 하드 게이트 범위를 42~70으로 통일
    rsi_hard_min = StrategyPolicy.RSI_MIN_NORMAL
    rsi_hard_max = StrategyPolicy.RSI_MAX_NORMAL
    hard_gate_rsi = (rsi_hard_min <= rsi <= rsi_hard_max)
    is_leader = is_rs_leader(relative_strength, regime_upper)
    # 볼린저 밴드 %B 상한: 일반장 PCT_B_MAX, RISK_OFF PCT_B_MAX_RISK_OFF (entry_signal에서는 RS 주도주 최소 0.75 보장; 후단 entry_gating은 0.90)
    pct_b_hard_max = (
        StrategyPolicy.PCT_B_MAX_RISK_OFF
        if regime_upper == "RISK_OFF"
        else StrategyPolicy.PCT_B_MAX
    )
    if is_leader:
        pct_b_hard_max = max(pct_b_hard_max, 0.75)
    hard_gate_bb = (StrategyPolicy.PCT_B_MIN <= pct_b <= pct_b_hard_max)
    # 저점 반등은 단기 이평이 중심선에 완전히 복귀하기 전의 회복 구간도 허용한다.
    hard_gate_ma = ma5 >= ma20 * StrategyPolicy.PULLBACK_MA_ALIGNMENT_RATIO

    # 2-1. MA20 단기 이격 과열 차단 (이격도 +2.5% 이하)
    hard_gate_disparity = current <= (ma20 * StrategyPolicy.MAX_MA20_DISPARITY)

    # 2-2. 캔들 윗꼬리(피뢰침/매도 폭탄) 차단
    high_0 = float(candles[0].get("high_price", current) or current)
    low_0 = float(candles[0].get("low_price", current) or current)
    open_0 = float(candles[0].get("opening_price", current) or current)
    candle_range = high_0 - low_0
    upper_shadow = high_0 - max(open_0, current)
    upper_shadow_ratio = (upper_shadow / candle_range) if candle_range > 0 else 0.0
    hard_gate_shadow = (upper_shadow_ratio <= StrategyPolicy.MAX_UPPER_SHADOW_RATIO)

    # 2-3. 호가 잔량비(Orderbook Ratio) 매도벽 압박 차단 (실시간 호가 데이터 존재 시)
    hard_gate_orderbook = True
    ob_reason = "호가 미제공"
    if orderbook is not None:
        fb = alpha_res.get("factor_breakdown", {})
        ob_ratio = float(fb.get("orderbook_smoothed_ratio") or fb.get("orderbook_raw_ratio") or 1.0)
        min_ob_required = StrategyPolicy.get_min_orderbook_ratio(regime_upper)
        hard_gate_orderbook = (ob_ratio >= min_ob_required)
        ob_reason = f"오더북 비율 {ob_ratio:.2f} {'>=' if hard_gate_orderbook else '<'} 기준 {min_ob_required:.2f}"

    # 2-3-1. 비메이저 알트 극저변동성(ATR% < 0.25%) 횡보 진입 차단 (수수료 대비 기대수익 부족 및 타임스탑 손실 방지)
    atr_pct_val = float(alpha_res.get("factor_breakdown", {}).get("atr_pct") or 0.0)
    hard_gate_atr = True
    if market and (not is_major_market(market)) and atr_pct_val > 0.0:
        hard_gate_atr = (atr_pct_val >= StrategyPolicy.MIN_ENTRY_ATR_PCT)

    # 2-4. RISK_OFF 약세장 시 MACD 가속도(Slope > 0) 검증 (고알파 80+ & 1H 추세 유지 시 비중 축소로 완화)
    hard_gate_macd_risk_off = True
    macd_soft_passed = False
    macd_fb = alpha_res.get("factor_breakdown", {})
    macd_slope = float(macd_fb.get("macd_slope", 0.0) or 0.0)
    macd_is_acc = bool(macd_fb.get("macd_is_accelerating", False))
    if regime_upper == "RISK_OFF":
        if "macd_slope" not in macd_fb:
            m_acc = calculate_macd_acceleration(prices)
            macd_slope = float(m_acc.get("slope", 0.0) or 0.0)
            macd_is_acc = bool(m_acc.get("is_accelerating", False))
        macd_raw_passed = (macd_slope > 0 or macd_is_acc)
        if macd_raw_passed:
            hard_gate_macd_risk_off = True
        elif total_score >= StrategyPolicy.RISK_OFF_MACD_SOFT_PASS_ALPHA and hard_gate_mtf:
            # 고알파·상위추세 유지 후보는 5분봉 MACD 기울기 미전환만으로 봉쇄하지 않고 비중을 축소해 허용한다.
            hard_gate_macd_risk_off = True
            macd_soft_passed = True
            alloc_multiplier = min(alloc_multiplier, StrategyPolicy.RISK_OFF_MACD_SOFT_PASS_ALLOC_RATIO)
        else:
            hard_gate_macd_risk_off = False

    hard_gates_passed = (
        hard_gate_btc and hard_gate_mtf and hard_gate_rsi and hard_gate_bb
        and hard_gate_ma and hard_gate_disparity and hard_gate_shadow and hard_gate_orderbook
        and hard_gate_atr and hard_gate_macd_risk_off
    )

    # 3. 저점권 반등 정량 게이트: 점수가 높아도 상단권 추격을 허용하지 않는다.
    rsi_min, rsi_max = (
        (StrategyPolicy.RSI_MIN_RISK_OFF, StrategyPolicy.RSI_MAX_RISK_OFF)
        if regime_upper == "RISK_OFF"
        else (StrategyPolicy.RSI_MIN_NORMAL, StrategyPolicy.RSI_MAX_NORMAL)
    )
    pct_b_min, pct_b_max = (
        (StrategyPolicy.PULLBACK_PCT_B_MIN_RISK_OFF, StrategyPolicy.PULLBACK_PCT_B_MAX_RISK_OFF)
        if regime_upper == "RISK_OFF"
        else (StrategyPolicy.PULLBACK_PCT_B_MIN_NORMAL, StrategyPolicy.PULLBACK_PCT_B_MAX_NORMAL)
    )
    if is_leader:
        pct_b_max = max(pct_b_max, 0.75)
    pullback_max_distance = (
        StrategyPolicy.PULLBACK_MAX_DISTANCE_RISK_OFF
        if regime_upper == "RISK_OFF"
        else StrategyPolicy.PULLBACK_MAX_DISTANCE_NORMAL
    )
    pullback_candles = candles[:StrategyPolicy.PULLBACK_LOOKBACK_BARS]
    recent_low = min(
        (float(c.get("low_price", c.get("trade_price", current)) or current) for c in pullback_candles),
        default=current,
    )
    recent_high = max(
        (float(c.get("high_price", c.get("trade_price", current)) or current) for c in pullback_candles),
        default=current,
    )
    distance_from_recent_low = ((current / recent_low) - 1.0) if recent_low > 0 else float("inf")
    distance_below_recent_high = ((recent_high / current) - 1.0) if current > 0 else 0.0
    previous_close = float(candles[1].get("trade_price", current) or current)
    # 확정봉의 양봉 전환(current >= open_0)은 필수 유지하여 하락 중 무계획 물타기를 막는다.
    # 직전 종가 회복은 0.2% 미세 버퍼를 허용하거나, 알파 점수가 우수한 종목(>= 55)은 양봉 전환만으로도 인정한다.
    rebound_confirmed = current >= open_0 and (
        current >= previous_close * 0.998
        or total_score >= StrategyPolicy.ALPHA_BUY_THRESHOLD
    )
    pullback_zone = pct_b_min <= pct_b <= pct_b_max
    near_recent_low = 0.0 <= distance_from_recent_low <= pullback_max_distance
    # 전고점 안전 마진 버퍼: 전고점(직전 12개봉 최고가) 턱밑 상투 매수 원천 차단
    # 고알파(78+)·비과열(%B<=0.70)·반등확인 통과 시에는 RS 주도주와 동일하게 0.3% 마진 + 비중 축소로 허용한다.
    pullback_soft_eligible = (
        (not is_leader)
        and total_score >= StrategyPolicy.PULLBACK_SOFT_PASS_MIN_ALPHA
        and pct_b <= StrategyPolicy.PULLBACK_SOFT_PASS_MAX_PCT_B
        and rebound_confirmed
    )
    min_dist_high = (
        StrategyPolicy.PULLBACK_MIN_DISTANCE_BELOW_HIGH * 0.5
        if (is_leader or pullback_soft_eligible)
        else StrategyPolicy.PULLBACK_MIN_DISTANCE_BELOW_HIGH
    )
    not_near_recent_high = distance_below_recent_high >= min_dist_high
    if (
        pullback_soft_eligible
        and not_near_recent_high
        and distance_below_recent_high < StrategyPolicy.PULLBACK_MIN_DISTANCE_BELOW_HIGH
    ):
        alloc_multiplier = min(alloc_multiplier, StrategyPolicy.PULLBACK_SOFT_PASS_ALLOC_RATIO)
    signal_5m = (
        ma5 >= ma20 * StrategyPolicy.PULLBACK_MA_ALIGNMENT_RATIO
        and rsi_min <= rsi <= rsi_max
        and pullback_zone
        and near_recent_low
        and not_near_recent_high
        and rebound_confirmed
    )
    normalized_entry_type = (entry_type or "CONFIRMED").upper()

    # 모멘텀 돌파 및 개미털기 스윕 상태 변수 초기화
    momentum_breakout_passed = False
    momentum_breakout_reason = "확인형 후보"
    momentum_mtf_allowed = mtf_allowed
    momentum_mtf_reason = mtf_reason
    shakeout_sweep_passed = False
    shakeout_sweep_reason = "확인형 후보"
    shakeout_sweep_details: dict[str, Any] = {}
    sweep_low = current
    if normalized_entry_type == "MOMENTUM_BREAKOUT":
        lookback = StrategyPolicy.MOMENTUM_BREAKOUT_LOOKBACK_BARS
        previous_candles = candles[1:lookback + 1]
        previous_high = max((float(c.get("high_price", c.get("trade_price", 0.0)) or 0.0) for c in previous_candles), default=0.0)
        previous_volumes = [float(c.get("candle_acc_trade_volume", 0.0) or 0.0) for c in candles[1:21]]
        average_volume = (sum(previous_volumes) / len(previous_volumes)) if previous_volumes else 0.0
        current_volume = float(candles[0].get("candle_acc_trade_volume", 0.0) or 0.0)
        current_open = float(candles[0].get("opening_price", current) or current)
        is_weekend = is_weekend_session(eval_dt)
        vol_ratio_required = (
            StrategyPolicy.WEEKEND_VOLUME_RATIO_MIN
            if is_weekend
            else StrategyPolicy.MOMENTUM_BREAKOUT_VOLUME_RATIO_MIN
        )
        volume_confirmed = average_volume > 0 and current_volume >= average_volume * vol_ratio_required

        breakout_target = (
            previous_high * StrategyPolicy.RS_LEADER_BREAKOUT_TOLERANCE
            if is_leader
            else previous_high
        )
        price_breakout = previous_high > 0 and (current > previous_high or (is_leader and current >= breakout_target))
        bullish_candle = current >= current_open
        momentum_rsi_passed = StrategyPolicy.MOMENTUM_BREAKOUT_RSI_MIN <= rsi <= (
            StrategyPolicy.MOMENTUM_BREAKOUT_RSI_MAX + 2.0 if is_leader else StrategyPolicy.MOMENTUM_BREAKOUT_RSI_MAX
        )
        if candles_1h and len(candles_1h) >= 20:
            momentum_ema20 = calculate_ema([float(c.get("trade_price", 0.0)) for c in candles_1h], 20)
            momentum_mtf_allowed = current_1h >= momentum_ema20 * StrategyPolicy.MOMENTUM_BREAKOUT_MTF_EMA20_RATIO
            momentum_mtf_reason = (
                f"1H {current_1h:.1f} {'>=' if momentum_mtf_allowed else '<'} "
                f"EMA20 {momentum_ema20:.1f} (모멘텀 기준 {StrategyPolicy.MOMENTUM_BREAKOUT_MTF_EMA20_RATIO:.3f})"
            )
        momentum_breakout_passed = price_breakout and volume_confirmed and bullish_candle and momentum_rsi_passed
        leader_tag = " [RS 주도주 특례]" if is_leader else ""
        weekend_tag = f" [주말 저유동성 가드(최소 {vol_ratio_required:.1f}배)]" if is_weekend else ""
        momentum_breakout_reason = (
            f"직전 {lookback}봉 고점 돌파={'통과' if price_breakout else '차단'}{leader_tag}{weekend_tag}, "
            f"거래량배수={(current_volume / average_volume) if average_volume > 0 else 0.0:.2f}, "
            f"양봉={'통과' if bullish_candle else '차단'}, RSI={'통과' if momentum_rsi_passed else '차단'}, "
            f"1H MTF={'통과' if momentum_mtf_allowed else '차단'}"
        )
    elif normalized_entry_type == "SHAKEOUT_SWEEP":
        shakeout_sweep_passed, shakeout_sweep_reason, sweep_low, shakeout_sweep_details = evaluate_shakeout_sweep_setup(
            candles=candles,
            current=current,
            rsi=rsi,
            pct_b=pct_b,
            btc_regime=btc_regime,
        )

    if normalized_entry_type == "MOMENTUM_BREAKOUT":
        # 약세장(RISK_OFF)에서는 원칙적으로 돌파 매수를 차단하되, 옵션 활성화 시 초고알파 RS 주도주만 소액 허용한다.
        if regime_upper == "RISK_OFF":
            allow_rs_breakout = (
                StrategyPolicy.RISK_OFF_ALLOW_RS_LEADER_BREAKOUT
                and is_leader
                and upper_shadow_ratio <= 0.25
                and total_score >= StrategyPolicy.RISK_OFF_RS_LEADER_BREAKOUT_MIN_ALPHA
            )
            if allow_rs_breakout:
                entry_alpha_threshold = StrategyPolicy.RISK_OFF_RS_LEADER_BREAKOUT_MIN_ALPHA
                hard_gate_disparity_momentum = current <= (ma20 * StrategyPolicy.MAX_MA20_DISPARITY_MOMENTUM)
                momentum_safety_passed = hard_gate_btc and momentum_mtf_allowed and hard_gate_disparity_momentum and hard_gate_shadow and hard_gate_orderbook
                allowed = momentum_safety_passed and momentum_breakout_passed
                if allowed:
                    alloc_multiplier = min(alloc_multiplier, StrategyPolicy.RISK_OFF_RS_LEADER_BREAKOUT_ALLOC_RATIO)
                    momentum_breakout_reason = f"[RISK_OFF RS주도주 소액돌파] {momentum_breakout_reason}"
            else:
                allowed = False
                momentum_breakout_passed = False
                momentum_breakout_reason = "RISK_OFF 약세장에서는 페이크 돌파 윗꼬리 급락 방지를 위해 모멘텀 돌파 진입 차단"
                entry_alpha_threshold = 999
        else:
            entry_alpha_threshold = get_momentum_breakout_alpha_threshold(
                btc_regime, night_active, relative_strength=relative_strength, is_weekend=is_weekend
            )
            # 모멘텀 돌파는 급등 캔들의 탄력을 감안하여 모멘텀 전용 이격도(최대 +5.0%)를 적용한다.
            hard_gate_disparity_momentum = current <= (ma20 * StrategyPolicy.MAX_MA20_DISPARITY_MOMENTUM)
            momentum_safety_passed = hard_gate_btc and momentum_mtf_allowed and hard_gate_disparity_momentum and hard_gate_shadow and hard_gate_orderbook
            allowed = momentum_safety_passed and momentum_breakout_passed and total_score >= entry_alpha_threshold
    elif normalized_entry_type == "SHAKEOUT_SWEEP":
        entry_alpha_threshold = get_shakeout_sweep_alpha_threshold(btc_regime, night_active)
        allowed = hard_gate_btc and shakeout_sweep_passed and total_score >= entry_alpha_threshold
    elif normalized_entry_type == "SWING":
        # 스윙(1H/4H 추세 추종): 5분봉 단타 눌림목 필터 대신 1H/4H 추세와
        # 최소한의 5분봉 단기 과열·전고점 정점 추격(0.00%)·매도벽·윗꼬리를 함께 검증한다.
        swing_1h_ok = True
        if candles_1h and len(candles_1h) >= 20:
            p1h_swing = [float(c.get("trade_price", 0.0)) for c in candles_1h]
            ema20_1h_swing = calculate_ema(p1h_swing, 20)
            ema50_1h_swing = calculate_ema(p1h_swing, min(len(p1h_swing), 50))
            swing_1h_ok = (
                current_1h >= ema20_1h_swing * StrategyPolicy.SWING_1H_EMA20_MIN_RATIO
                and ema20_1h_swing >= ema50_1h_swing * StrategyPolicy.SWING_1H_EMA_ALIGNMENT_RATIO
            )
        swing_rsi_ok = rsi_hard_min <= rsi <= StrategyPolicy.SWING_MAX_RSI
        swing_pct_b_ok = pct_b <= StrategyPolicy.SWING_MAX_PCT_B
        swing_not_near_high = distance_below_recent_high >= StrategyPolicy.SWING_MIN_DISTANCE_BELOW_HIGH
        swing_disparity_ok = current <= (ma20 * StrategyPolicy.MAX_MA20_DISPARITY_MOMENTUM)
        swing_not_dumping = current >= (open_0 * 0.992)
        swing_rs_ok = True
        swing_entry_style = "PULLBACK_SUPPORT"
        us_session_active = is_us_volatility_session(eval_dt)
        adaptive_session_active = (
            us_session_active and StrategyPolicy.is_swing_adaptive_session_filter_enabled(exchange)
        )
        if regime_upper == "RISK_OFF":
            # 약세장 유연형 스윙은 BTC 대비 독자 강세(RS +1.5% 이상, 소수 비율 기준) 주도주만 허용한다.
            min_risk_off_rs_ratio = StrategyPolicy.SWING_RISK_OFF_MIN_RS_PCT / 100.0
            eff_rs_for_swing = float(
                alpha_res["factor_breakdown"].get("rolling_rs_composite", relative_strength)
                if use_swing_mtf_alpha
                else relative_strength
            )
            swing_rs_ok = eff_rs_for_swing >= min_risk_off_rs_ratio
            entry_alpha_threshold = (
                StrategyPolicy.SWING_MTF_MIN_ALPHA_SCORE_RISK_OFF
                if use_swing_mtf_alpha
                else StrategyPolicy.SWING_MIN_ALPHA_SCORE_RISK_OFF
            )
        else:
            entry_alpha_threshold = (
                StrategyPolicy.SWING_MTF_MIN_ALPHA_SCORE
                if use_swing_mtf_alpha
                else StrategyPolicy.SWING_MIN_ALPHA_SCORE
            )
        atr_norm_dist_val = float(alpha_res["factor_breakdown"].get("atr_norm_dist_1h", 0.0) or 0.0)
        swing_entry_style = classify_swing_entry_style(atr_norm_dist_val, pct_b, distance_below_recent_high)
        alpha_res["factor_breakdown"]["swing_entry_style"] = swing_entry_style
        alpha_res["factor_breakdown"]["is_us_session"] = us_session_active
        if adaptive_session_active and swing_entry_style == "BREAKOUT_CHASE":
            entry_alpha_threshold += StrategyPolicy.SWING_US_SESSION_CHASE_ALPHA_PENALTY
            alloc_multiplier = min(alloc_multiplier, StrategyPolicy.SWING_US_SESSION_CHASE_ALLOC_RATIO)
        allowed = (
            hard_gate_btc
            and swing_1h_ok
            and swing_rsi_ok
            and swing_pct_b_ok
            and swing_not_near_high
            and swing_disparity_ok
            and hard_gate_shadow
            and hard_gate_orderbook
            and swing_not_dumping
            and swing_rs_ok
            and total_score >= entry_alpha_threshold
        )
    else:
        # 알파 점수는 후보 품질 확인용이며, 저점권 반등 하드 게이트를 우회할 수 없다.
        # 심야 기준도 점수 계산과 같은 단일 함수에서 가져와 주문 경로 불일치를 막는다.
        entry_alpha_threshold = get_alpha_buy_threshold(btc_regime, night_active)
        allowed = hard_gates_passed and signal_5m and total_score >= entry_alpha_threshold

    # 4. [과제 A] StrategyPolicy SSOT 기반 동적 손익비 산출
    atr_data = calculate_atr(candles, period=14)
    volatility = atr_data["atr"]
    atr_pct = atr_data["atr_pct"]

    is_major = is_major_market(market)
    is_bull = (regime_upper == "BULL_TREND")
    swing_risk_profile: dict[str, Any] | None = None
    if normalized_entry_type == "SWING":
        swing_risk_profile = calculate_swing_dynamic_exit_plan(
            entry_price=current,
            candles_4h=candles_4h,
            market=market,
            enabled=StrategyPolicy.is_swing_dynamic_risk_enabled(exchange),
        )
        stop_offset = current * float(swing_risk_profile["stop_dist_pct"])
        target_offset = current * float(swing_risk_profile["tp2_pct"])
        target_price = current + target_offset
        stop_loss = current - stop_offset
    elif normalized_entry_type == "SHAKEOUT_SWEEP":
        # 개미털기 역매수: 스윕 최저점 바로 아래를 손절선으로 잡되 -1.0%~-2.0% 범위로 클램프
        sweep_stop = sweep_low * 0.995
        max_sl = current * (1.0 - StrategyPolicy.SHAKEOUT_SWEEP_MAX_STOP_PCT)
        min_sl = current * (1.0 - StrategyPolicy.SHAKEOUT_SWEEP_MIN_STOP_PCT)
        stop_loss = max(sweep_stop, max_sl)
        stop_loss = min(stop_loss, min_sl)
        stop_offset = current - stop_loss
        target_offset = max(current * StrategyPolicy.SHAKEOUT_SWEEP_TARGET_PCT, stop_offset * 2.0)
        target_price = current + target_offset
    elif is_major:
        min_tgt_pct = StrategyPolicy.MAJOR_MIN_TARGET_PCT
        min_stp_pct = StrategyPolicy.MAJOR_MIN_STOP_PCT
        target_offset = max(current * min_tgt_pct, volatility * StrategyPolicy.ATR_TARGET_MULTIPLIER)
        target_price = current + target_offset
        stop_offset = max(current * min_stp_pct, volatility * StrategyPolicy.ATR_STOP_MULTIPLIER)
        stop_loss = current - stop_offset
    elif is_bull:
        min_tgt_pct = StrategyPolicy.BULL_PARTIAL_TP_1_PCT
        min_stp_pct = StrategyPolicy.BULL_STOP_LOSS_PCT
        target_offset = max(current * min_tgt_pct, volatility * StrategyPolicy.ATR_TARGET_MULTIPLIER)
        target_price = current + target_offset
        stop_offset = max(current * min_stp_pct, volatility * StrategyPolicy.ATR_STOP_MULTIPLIER)
        stop_loss = current - stop_offset
    else:
        min_tgt_pct = StrategyPolicy.MIN_TARGET_PCT
        min_stp_pct = StrategyPolicy.MIN_STOP_PCT
        target_offset = max(current * min_tgt_pct, volatility * StrategyPolicy.ATR_TARGET_MULTIPLIER)
        target_price = current + target_offset
        stop_offset = max(current * min_stp_pct, volatility * StrategyPolicy.ATR_STOP_MULTIPLIER)
        stop_loss = current - stop_offset

    checklist_details = {
        "alpha_score": alpha_res["total_score"],
        "alpha_threshold": entry_alpha_threshold,
        "is_night": night_active,
        "entry_type": normalized_entry_type,
        "factor_breakdown": alpha_res["factor_breakdown"],
        "hard_gates": {
            "all_passed": hard_gates_passed,
            "btc_regime": {"pass": hard_gate_btc, "regime": btc_regime},
            "mtf_trend": {"pass": hard_gate_mtf, "detail": mtf_reason},
            "rsi_guard": {"pass": hard_gate_rsi, "value": rsi, "min": rsi_hard_min, "max": rsi_hard_max},
            "bb_guard": {"pass": hard_gate_bb, "value": round(pct_b, 3), "min": StrategyPolicy.PCT_B_MIN, "max": pct_b_hard_max},
            "ma_alignment": {"pass": hard_gate_ma, "ma5": round(ma5, 2), "ma20": round(ma20, 2)},
            "disparity_guard": {"pass": hard_gate_disparity, "current": round(current, 2), "limit": round(ma20 * StrategyPolicy.MAX_MA20_DISPARITY, 2)},
            "shadow_guard": {"pass": hard_gate_shadow, "ratio": round(upper_shadow_ratio, 3), "max": StrategyPolicy.MAX_UPPER_SHADOW_RATIO},
            "pullback_zone": {"pass": pullback_zone, "value": round(pct_b, 3), "min": pct_b_min, "max": pct_b_max},
            "near_recent_low": {"pass": near_recent_low, "recent_low": round(recent_low, 2), "distance_pct": round(distance_from_recent_low * 100, 2), "max_distance_pct": round(pullback_max_distance * 100, 2)},
            "not_near_recent_high": {"pass": not_near_recent_high, "distance_pct": round(distance_below_recent_high * 100, 2), "min_distance_pct": round(StrategyPolicy.PULLBACK_MIN_DISTANCE_BELOW_HIGH * 100, 2)},
            "rebound_confirmation": {"pass": rebound_confirmed, "current": round(current, 2), "previous_close": round(previous_close, 2), "open": round(open_0, 2)},
        },
        "ma_alignment": {"pass": hard_gate_ma, "ma5": round(ma5, 2), "ma20": round(ma20, 2)},
        "rsi_range": {"pass": (rsi_min <= rsi <= rsi_max), "value": rsi, "min": rsi_min, "max": rsi_max},
        "bollinger_pct_b": {"pass": (pct_b_min <= pct_b <= pct_b_max), "value": round(pct_b, 3), "min": pct_b_min, "max": pct_b_max},
        "mtf_1h_trend": {"pass": mtf_allowed, "detail": mtf_reason},
        "momentum_breakout": {
            "pass": momentum_breakout_passed,
            "detail": momentum_breakout_reason,
            "mtf_pass": momentum_mtf_allowed,
            "mtf_detail": momentum_mtf_reason,
        },
        "shakeout_sweep": {
            "pass": shakeout_sweep_passed,
            "detail": shakeout_sweep_reason,
            "sweep_low": sweep_low,
            "details": shakeout_sweep_details,
        },
        "btc_regime": {"pass": regime_upper not in ("CRASH", "BEAR_VOLATILE"), "regime": btc_regime},
    }

    reasons = [
        f"하드게이트 {'통과' if hard_gates_passed else '차단'}",
        f"알파스코어 {alpha_res['total_score']}점",
        f"MA5 {'>' if ma5 > ma20 else '<='} MA20",
        f"RSI {rsi:.1f}",
        f"%B {pct_b:.2f}",
        f"저점거리 {distance_from_recent_low * 100:.2f}%",
        f"최근고점대비 {distance_below_recent_high * 100:.2f}%",
        f"반등확인 {'통과' if rebound_confirmed else '차단'}",
        f"이격 {'안정' if hard_gate_disparity else '과열차단'}",
        mtf_reason,
    ]
    if regime_upper == "RISK_OFF":
        if macd_soft_passed:
            reasons.append("MACD가속도 고알파완화(비중축소)")
        else:
            reasons.append(f"MACD가속도 {'양수통과' if hard_gate_macd_risk_off else '비양수차단'}")
    if normalized_entry_type == "MOMENTUM_BREAKOUT":
        reasons.append(f"모멘텀 돌파 {momentum_breakout_reason}")
    elif normalized_entry_type == "SHAKEOUT_SWEEP":
        reasons.append(f"개미털기 스윕 {shakeout_sweep_reason}")
    elif normalized_entry_type == "SWING":
        if not swing_not_near_high:
            reasons.append(
                f"스윙 전고점 근접 차단({distance_below_recent_high * 100:.2f}% < {StrategyPolicy.SWING_MIN_DISTANCE_BELOW_HIGH * 100:.2f}%)"
            )
        if not swing_pct_b_ok:
            reasons.append(f"스윙 %B 과열 차단({pct_b:.2f} > {StrategyPolicy.SWING_MAX_PCT_B:.2f})")
        if not swing_rsi_ok:
            reasons.append(f"스윙 RSI 과열 차단({rsi:.1f} > {StrategyPolicy.SWING_MAX_RSI:.1f})")

    final_target_price = round(target_price, 4 if current < 1.0 else 2)
    final_stop_loss = round(stop_loss, 4 if current < 1.0 else 2)
    return {
        "allow_buy": allowed,
        "reason": ", ".join(reasons),
        "entry_price": current,
        "target_price": final_target_price,
        "stop_loss": final_stop_loss,
        "atr": volatility,
        "atr_pct": atr_pct,
        "rsi": rsi,
        "pct_b": pct_b,
        "alpha_score": alpha_res["total_score"],
        "alloc_multiplier": round(alloc_multiplier, 3),
        "entry_type": normalized_entry_type,
        "is_rs_leader": is_leader,
        "momentum_breakout_passed": momentum_breakout_passed,
        "momentum_breakout": {
            "pass": momentum_breakout_passed,
            "detail": momentum_breakout_reason,
        },
        "shakeout_sweep_passed": shakeout_sweep_passed,
        "shakeout_sweep": {
            "pass": shakeout_sweep_passed,
            "detail": shakeout_sweep_reason,
            "sweep_low": sweep_low,
            "details": shakeout_sweep_details,
        },
        # 주문 원장에 그대로 보관할 수 있는 진입 시점의 결정론적 지표 스냅샷이다.
        "strategy_snapshot": {
            "entry_btc_regime": btc_regime,
            "entry_type": normalized_entry_type,
            "momentum_breakout": {
                "pass": momentum_breakout_passed,
                "detail": momentum_breakout_reason,
            },
            "shakeout_sweep": {
                "pass": shakeout_sweep_passed,
                "detail": shakeout_sweep_reason,
                "sweep_low": sweep_low,
                "details": shakeout_sweep_details,
            },
            "alpha_score": alpha_res["total_score"],
            "factor_breakdown": dict(alpha_res["factor_breakdown"]),
            "indicators": {
                "rsi": rsi,
                "pct_b": pct_b,
                "recent_low": recent_low,
                "recent_high": recent_high,
                "distance_from_recent_low_pct": distance_from_recent_low * 100,
                "distance_below_recent_high_pct": distance_below_recent_high * 100,
                "pullback_zone": pullback_zone,
                "rebound_confirmed": rebound_confirmed,
                "atr": volatility,
                "atr_pct": atr_pct,
                "mtf_state": mtf_reason,
                "orderbook_score": alpha_res["factor_breakdown"].get("orderflow_score", 10),
                "orderbook_raw_ratio": alpha_res["factor_breakdown"].get("orderbook_raw_ratio", 1.0),
                "orderbook_smoothed_ratio": alpha_res["factor_breakdown"].get("orderbook_smoothed_ratio", 1.0),
                "orderbook_sample_count": alpha_res["factor_breakdown"].get("orderbook_sample_count", 0),
                "macd_slope": macd_slope,
                "macd_is_accelerating": macd_is_acc,
                "macd_momentum_state": macd_fb.get("macd_momentum_state", alpha_res.get("macd_state", "NEUTRAL")),
                "hard_gate_macd_risk_off": hard_gate_macd_risk_off,
            },
            "entry_reason": ", ".join(reasons),
            "target_price": final_target_price,
            "stop_loss": final_stop_loss,
            **({"swing_risk_profile": dict(swing_risk_profile)} if swing_risk_profile else {}),
        },
        **({"swing_risk_profile": dict(swing_risk_profile)} if swing_risk_profile else {}),
        "factor_breakdown": alpha_res["factor_breakdown"],
        "checklist": checklist_details,
        "risk_reward_ratio": round(target_offset / stop_offset, 2) if stop_offset > 0 else 1.5,
        "checklist_details": checklist_details,
    }


def recovery_rebound_signal(
    candles: list[dict[str, Any]],
    candles_1h: list[dict[str, Any]] | None,
    btc_regime: str,
    orderbook: dict[str, Any] | None,
    market: str,
    exchange: str,
    relative_strength: float,
    candidate_trade_value: float,
    is_night: bool | None = None,
) -> dict[str, Any]:
    """급락 뒤 반등 후보를 위한 별도 진입 신호를 계산한다.

    일반 RISK_OFF 신호의 기준을 완화하지 않는다. 일반 신호가 상위 시간봉 EMA20을
    엄격히 요구해 반등 초입을 놓친 경우에만, 충분한 독자 강도와 확정봉 반등을 갖춘
    후보를 축소 비중으로 승인하기 위한 보수적 보조 경로다.
    """
    base = entry_signal(
        candles=candles,
        candles_1h=candles_1h,
        btc_regime=btc_regime,
        orderbook=orderbook,
        market=market,
        exchange=exchange,
        is_night=is_night,
    )
    checklist = dict(base.get("checklist_details", {}))
    hard_gates = dict(checklist.get("hard_gates", {}))
    regime_upper = str(btc_regime).upper()

    # 반등 경로는 CRASH/데이터 부족을 절대로 우회하지 않는다.
    if not StrategyPolicy.RECOVERY_REBOUND_ENABLED:
        return {**base, "allow_buy": False, "policy_mode": "RECOVERY_REBOUND", "reason": "반등 전용 정책 비활성"}
    if regime_upper != "RISK_OFF":
        return {**base, "allow_buy": False, "policy_mode": "RECOVERY_REBOUND", "reason": f"반등 전용 정책 대상 아님 (레짐: {btc_regime})"}
    if not candles_1h or len(candles_1h) < 20:
        return {**base, "allow_buy": False, "policy_mode": "RECOVERY_REBOUND", "reason": "1시간봉 데이터 부족으로 반등 진입 차단"}

    prices_1h = [float(c.get("trade_price", 0.0) or 0.0) for c in candles_1h]
    current_1h = prices_1h[0]
    ema20_1h = calculate_ema(prices_1h, 20)
    mtf_recovery_pass = current_1h >= ema20_1h * StrategyPolicy.RECOVERY_REBOUND_MTF_EMA20_RATIO

    # 기존 하드게이트 중 MTF만 반등용 허용 폭으로 대체한다. 나머지 안전 조건은 동일하다.
    core_gate_names = ("btc_regime", "rsi_guard", "bb_guard", "ma_alignment", "disparity_guard", "shadow_guard")
    core_gates_passed = all(bool(hard_gates.get(name, {}).get("pass", False)) for name in core_gate_names)
    pullback_gate_names = ["pullback_zone", "near_recent_low", "rebound_confirmation"]
    if "not_near_recent_high" in hard_gates:
        pullback_gate_names.append("not_near_recent_high")
    pullback_passed = all(bool(hard_gates.get(name, {}).get("pass", False)) for name in pullback_gate_names)
    alpha_score = int(base.get("alpha_score", 0) or 0)
    rs_passed = float(relative_strength) >= StrategyPolicy.RECOVERY_REBOUND_RS_MIN
    liquidity_passed = float(candidate_trade_value) >= StrategyPolicy.MIN_TRADE_VALUE_RISK_OFF

    # 반등 전용의 기본 엄선 기준과 현 세션의 일반 알파 기준 중 더 높은 값을 적용한다.
    # 이로써 심야 RISK_OFF에서 75점 반등 신호가 80점 일반 심야 기준을 우회하지 못한다.
    alpha_threshold = max(
        StrategyPolicy.RECOVERY_REBOUND_ALPHA_THRESHOLD,
        get_alpha_buy_threshold(btc_regime, is_night),
    )
    allow_buy = core_gates_passed and pullback_passed and mtf_recovery_pass and rs_passed and liquidity_passed and alpha_score >= alpha_threshold
    reasons = [
        f"반등 전용 {'승인' if allow_buy else '차단'}",
        f"알파 {alpha_score}점(기준 {alpha_threshold}점)",
        f"RS {relative_strength * 100:+.2f}%",
        f"1H {current_1h:.2f} {'>=' if mtf_recovery_pass else '<'} EMA20 {ema20_1h:.2f} × {StrategyPolicy.RECOVERY_REBOUND_MTF_EMA20_RATIO:.3f}",
        f"기존 핵심게이트 {'통과' if core_gates_passed else '차단'}",
        f"확정봉 반등 {'통과' if pullback_passed else '차단'}",
    ]
    snapshot = dict(base.get("strategy_snapshot", {}))
    snapshot.update({
        "entry_type": "RECOVERY_REBOUND",
        "recovery_rebound": {
            "allow_buy": allow_buy,
            "relative_strength": float(relative_strength),
            "candidate_trade_value": float(candidate_trade_value),
            "mtf_recovery_pass": mtf_recovery_pass,
            "alpha_threshold": alpha_threshold,
        },
    })
    return {
        **base,
        "allow_buy": allow_buy,
        "policy_mode": "RECOVERY_REBOUND",
        "reason": ", ".join(reasons),
        "strategy_snapshot": snapshot,
        "recovery_checklist": {
            "core_gates_passed": core_gates_passed,
            "pullback_passed": pullback_passed,
            "mtf_recovery_pass": mtf_recovery_pass,
            "rs_passed": rs_passed,
            "liquidity_passed": liquidity_passed,
            "alpha_passed": alpha_score >= alpha_threshold,
        },
    }


def has_confirmed_swing_trend_candles(candles_4h: list[dict[str, Any]] | None) -> bool:
    """스윙 EMA20 판정에 필요한 4시간 확정봉 20개가 있는지 확인한다."""
    return bool(select_completed_candles(candles_4h or [], 20))


ListingMaturity = Literal["MATURE", "NEW_LISTING", "INSUFFICIENT"]

# 성숙(MATURE) 경로 1차 퀀트 게이트용 최소 원시 5분봉 개수
MATURE_MIN_RAW_5M_CANDLES = 20


def get_minimum_raw_5m_candles(maturity: ListingMaturity) -> int:
    """경로별 5분봉 최소 원시 개수. classify_listing_maturity() 판정 이후 사용."""
    if maturity == "NEW_LISTING":
        return StrategyPolicy.NEW_LISTING_MIN_5M_COMPLETED + 1
    if maturity == "MATURE":
        return MATURE_MIN_RAW_5M_CANDLES
    return 0


def should_block_for_minimum_candles(
    require_minimum_candles: bool,
    maturity: ListingMaturity,
    candles_5m: list[dict[str, Any]] | None,
) -> bool:
    """업비트 등 require_minimum_candles 프로필에서 경로별 최소 봉 수 미달 시 True."""
    if not require_minimum_candles or maturity == "INSUFFICIENT":
        return False
    min_raw = get_minimum_raw_5m_candles(maturity)
    if min_raw <= 0:
        return False
    return not candles_5m or len(candles_5m) < min_raw


def _parse_candle_timestamp_kst(candle: dict[str, Any]) -> datetime | None:
    """캔들 시각 필드를 KST datetime으로 변환한다. 파싱 실패 시 None."""
    raw = candle.get("candle_date_time_kst") or candle.get("candle_date_time_utc")
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    normalized = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=KST)
    return parsed.astimezone(KST)


def get_oldest_candle_age_hours(candles: list[dict[str, Any]] | None) -> float | None:
    """최신순 캔들 목록에서 가장 오래된 봉의 경과 시간(시간)을 반환한다."""
    if not candles:
        return None
    oldest_ts = _parse_candle_timestamp_kst(candles[-1])
    if oldest_ts is None:
        return None
    age = get_kst_now() - oldest_ts
    return max(0.0, age.total_seconds() / 3600.0)


def is_within_new_listing_age_window(
    candles_4h: list[dict[str, Any]] | None,
    *,
    max_age_hours: int | None = None,
) -> bool:
    """4H 이력이 부족한 종목이 신규상장 윈도우 안에 있는지 확인한다."""
    limit_hours = max_age_hours if max_age_hours is not None else StrategyPolicy.get_new_listing_max_age_hours()
    age_hours = get_oldest_candle_age_hours(candles_4h)
    if age_hours is None:
        # 빈 응답·파싱 실패는 상장 직후 증거가 아니므로 신규 진입을 fail-closed한다.
        return False
    return age_hours <= float(limit_hours)


def classify_listing_maturity(
    candles_4h: list[dict[str, Any]] | None,
    candles_1h: list[dict[str, Any]] | None,
    candles_5m: list[dict[str, Any]] | None,
    four_hour_history_status: str | None = None,
) -> ListingMaturity:
    """
    캔들 이력으로 성숙(MATURE)·신규상장(NEW_LISTING)·부족(INSUFFICIENT)을 판정한다.
    - MATURE: 4H 확정 20개 이상 → 기존 CONFIRMED/모멘텀/스윙 경로
    - NEW_LISTING: 신뢰 가능한 희소 4H 이력 + 5분 확정봉 최소 충족 + 상장 윈도우 내
    - INSUFFICIENT: 5분봉도 부족하거나 상장 윈도우 초과
    """
    # 빈 배열·예외·형식 오류는 상장 이력 부족과 구분해야 한다. 구분할 수 없으면 매수를 막는다.
    history_status = str(four_hour_history_status or ("AVAILABLE" if candles_4h else "UNAVAILABLE")).upper()
    if history_status != "AVAILABLE" or not candles_4h:
        return "INSUFFICIENT"

    if has_confirmed_swing_trend_candles(candles_4h):
        return "MATURE"

    min_5m = StrategyPolicy.NEW_LISTING_MIN_5M_COMPLETED
    completed_5m = select_completed_candles(candles_5m or [], min_5m)
    if len(completed_5m) < min_5m:
        return "INSUFFICIENT"

    if not is_within_new_listing_age_window(candles_4h):
        return "INSUFFICIENT"

    return "NEW_LISTING"


def is_new_listing_eligible(
    maturity: ListingMaturity,
    *,
    acc_trade_price_24h: float,
    change_rate: float,
    relative_strength: float,
    btc_regime: str = "NORMAL",
    exchange: str | None = None,
) -> tuple[bool, str]:
    """NEW_LISTING 경로 후보가 하드 안전 조건을 충족하는지 검증한다."""
    if maturity != "NEW_LISTING":
        return False, f"신규상장 경로 아님(maturity={maturity})"
    if not StrategyPolicy.is_new_listing_enabled(exchange):
        return False, "신규상장 경로 비활성화(NEW_LISTING_ENABLED=false)"

    regime_upper = str(btc_regime or "NORMAL").upper()
    if regime_upper == "CRASH":
        return False, f"신규상장 진입 불가 BTC 레짐({regime_upper})"

    min_trade_value = StrategyPolicy.get_new_listing_min_trade_value_24h(regime_upper)
    trade_value = float(acc_trade_price_24h or 0.0)
    if trade_value < min_trade_value:
        return False, (
            f"24h 거래대금 부족({trade_value:,.0f}원 < {min_trade_value:,.0f}원)"
        )

    if regime_upper == "RISK_OFF":
        min_change = StrategyPolicy.NEW_LISTING_MIN_CHANGE_RATE_RISK_OFF
        max_change = StrategyPolicy.NEW_LISTING_MAX_CHANGE_RATE_RISK_OFF
        min_rs = StrategyPolicy.NEW_LISTING_MIN_RS_RISK_OFF
    else:
        min_change = StrategyPolicy.NEW_LISTING_MIN_CHANGE_RATE
        max_change = StrategyPolicy.NEW_LISTING_MAX_CHANGE_RATE
        min_rs = StrategyPolicy.NEW_LISTING_MIN_RS
    change = float(change_rate or 0.0)
    rs = float(relative_strength or 0.0)

    if change < min_change:
        return False, f"당일 상승률 부족({change * 100:.2f}% < {min_change * 100:.1f}%)"
    if change > max_change:
        return False, f"당일 상승률 과열({change * 100:.2f}% > {max_change * 100:.1f}%)"
    if rs < min_rs:
        return False, f"BTC 대비 RS 부족({rs * 100:.2f}% < {min_rs * 100:.1f}%)"

    return True, "신규상장 단타 후보 자격 충족"


def should_force_swing_data_unavailable_exit(outage_duration_sec: float) -> bool:
    """4H 데이터 불능이 장시간 지속될 때만 무기한 보유 방지 보호 청산을 허용한다."""
    return outage_duration_sec >= StrategyPolicy.SWING_4H_DATA_UNAVAILABLE_MAX_HOLD_SECONDS


def evaluate_swing_trend_entry(
    candles_4h: list[dict[str, Any]] | None,
    current_price: float,
    buffer_ratio: float = StrategyPolicy.SWING_ENTRY_EMA20_BUFFER_RATIO,
    candles_1h: list[dict[str, Any]] | None = None,
    require_1h: bool = False,
) -> tuple[bool, str]:
    """
    스윙 포지션의 추세 지지선 진입 적격성 (Trend-Support Entry Gate) 판정
    - 4시간봉 확정 캔들의 EMA20 대비 buffer_ratio(기본 1.005, +0.5% 이상 지지) 상단 안착 여부 검증
    - 1시간봉 확정 캔들이 전달된 경우 1H 현재가 >= 1H EMA20 및 1H EMA20/EMA50 정배열을 함께 검증
    - 현재가가 4H EMA20 * buffer_ratio 미달인 역배열/하락추세 종목은 진입을 차단하여
      진입 직후 SWING_TREND_STOP에 걸려 조기 청산되는 자가당착을 원천 방지함
    - 4H 확정봉 부족(20개 미만) 시 Fail-Closed 차단
    """
    if current_price <= 0:
        return False, "현재가 오류로 스윙 진입 차단"

    completed = select_completed_candles(candles_4h or [], 20)
    if not completed:
        return False, "4H 확정봉 부족으로 스윙 진입 차단"

    prices = [float(c.get("trade_price", 0.0)) for c in completed]
    ema20 = calculate_ema(prices, 20)
    threshold = ema20 * buffer_ratio

    if current_price < threshold:
        gap_pct = (current_price - ema20) / ema20 * 100.0
        return False, f"스윙 4H EMA20 지지선 미달 진입 차단: 현재가 {current_price:,.2f}원 < 4H EMA20 {ema20:,.2f}원 ({gap_pct:+.2f}%)"

    max_disparity = getattr(StrategyPolicy, "SWING_MAX_4H_EMA20_DISPARITY", 1.15)
    if max_disparity > 0 and current_price > ema20 * max_disparity:
        gap_pct = (current_price - ema20) / ema20 * 100.0
        return False, f"스윙 4H EMA20 과열 이격 진입 차단: 현재가 {current_price:,.2f}원 > 4H EMA20 {ema20:,.2f}원 ({gap_pct:+.2f}%)"

    if require_1h and not candles_1h:
        return False, "1H 확정봉 미제공으로 스윙 진입 차단"

    if candles_1h:
        completed_1h = select_completed_candles(candles_1h, 20)
        if not completed_1h:
            return False, "1H 확정봉 부족으로 스윙 진입 차단"
        prices_1h = [float(c.get("trade_price", 0.0)) for c in completed_1h]
        ema20_1h = calculate_ema(prices_1h, 20)
        ema50_1h = calculate_ema(prices_1h, min(len(prices_1h), 50))
        if current_price < ema20_1h * StrategyPolicy.SWING_1H_EMA20_MIN_RATIO:
            gap_1h_pct = (current_price - ema20_1h) / ema20_1h * 100.0
            return False, f"스윙 1H EMA20 지지선 미달 진입 차단: 현재가 {current_price:,.2f}원 < 1H EMA20 {ema20_1h:,.2f}원 ({gap_1h_pct:+.2f}%)"
        if ema20_1h < ema50_1h * StrategyPolicy.SWING_1H_EMA_ALIGNMENT_RATIO:
            return False, f"스윙 1H EMA20/50 역배열 진입 차단: 1H EMA20 {ema20_1h:,.2f}원 < EMA50 {ema50_1h:,.2f}원"

    gap_pct = (current_price - ema20) / ema20 * 100.0
    label = "1H/4H 추세 지지 확인" if candles_1h else "4H EMA20 추세 지지 확인"
    return True, f"스윙 {label}: 현재가 {current_price:,.2f}원 >= 4H EMA20 {ema20:,.2f}원 ({gap_pct:+.2f}%)"


def evaluate_swing_trend_exit(
    candles_4h: list[dict[str, Any]],
    current_price: float,
    buffer_ratio: float = StrategyPolicy.SWING_TREND_EXIT_BUFFER_RATIO,
    candles_1h: list[dict[str, Any]] | None = None,
    confirm_with_1h: bool = False,
) -> tuple[bool, str]:
    """
    스윙 포지션의 추세 지지선 이탈 기반 청산 (Trend-Stop) 판정
    - 1순위: 직전 4H 확정봉 종가가 4H EMA20 * buffer_ratio(기본 0.985) 미만이면 즉시 청산
    - 2순위: 4H 확정봉 종가는 지지 중이나 실시간 가격이 이탈한 경우, confirm_with_1h=True이고
      1H 확정봉 20개 이상이 확보되면 직전 1H 확정봉 종가 < 1H EMA20 동시 확인 시에만 청산
    - confirm_with_1h=False 또는 1H 확정봉 미제공 시 기존 실시간 이탈 판정을 유지해 하위 호환 보장
    - 업비트 4시간봉(240분봉) 마감 주기: 01:00, 05:00, 09:00, 13:00, 17:00, 21:00 KST
    - 캔들 부족 시 관망 (Fail-Safe)
    """
    if current_price <= 0:
        return False, "현재가 오류로 4H 추세 판정 보류"

    completed = select_completed_candles(candles_4h or [], 20)
    if not completed:
        return False, "4H 확정봉 부족: 신규 BUY 차단 및 기존 포지션 보호 모드"

    prices = [float(c.get("trade_price", 0.0)) for c in completed]
    ema20 = calculate_ema(prices, 20)
    threshold = ema20 * buffer_ratio
    last_4h_close = prices[0]

    if 0 < last_4h_close < threshold:
        drop_pct = (last_4h_close - ema20) / ema20 * 100.0
        return (
            True,
            f"스윙 추세 이탈 청산(4H 확정 종가): 직전 4H 종가 {last_4h_close:,.2f}원 < 4H EMA20 {ema20:,.2f}원의 {buffer_ratio*100:.1f}% ({drop_pct:+.2f}%)",
        )

    if current_price < threshold:
        drop_pct = (current_price - ema20) / ema20 * 100.0
        if confirm_with_1h and candles_1h:
            completed_1h = select_completed_candles(candles_1h, 20)
            if completed_1h:
                prices_1h = [float(c.get("trade_price", 0.0)) for c in completed_1h]
                ema20_1h = calculate_ema(prices_1h, 20)
                last_1h_close = prices_1h[0]
                if 0 < last_1h_close < ema20_1h:
                    gap_1h_pct = (last_1h_close - ema20_1h) / ema20_1h * 100.0
                    return (
                        True,
                        f"스윙 추세 이탈 청산(4H 장중+1H 확정 이탈): 현재가 {current_price:,.2f}원 < 4H EMA20 {ema20:,.2f}원의 {buffer_ratio*100:.1f}% ({drop_pct:+.2f}%), "
                        f"1H 종가 {last_1h_close:,.2f}원 < 1H EMA20 {ema20_1h:,.2f}원 ({gap_1h_pct:+.2f}%)",
                    )
                return (
                    False,
                    f"스윙 추세 장중 이탈 보류(1H 확정 지지 유지): 현재가 {current_price:,.2f}원 < 4H EMA20 {ema20:,.2f}원의 {buffer_ratio*100:.1f}% ({drop_pct:+.2f}%), "
                    f"1H 종가 {last_1h_close:,.2f}원 >= 1H EMA20 {ema20_1h:,.2f}원",
                )
        return True, f"스윙 추세 이탈 청산: 현재가 {current_price:,.2f}원 < 4H EMA20 {ema20:,.2f}원의 {buffer_ratio*100:.1f}% ({drop_pct:+.2f}%)"

    return False, f"스윙 추세 양호: 현재가 {current_price:,.2f}원 >= 4H EMA20 {ema20:,.2f}원 지지"

