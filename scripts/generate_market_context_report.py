#!/usr/bin/env python3
"""
통합형 「외부 시장 환경 + 봇 대응 복기」 일일 리포트 CLI 실행 도구.
"""

import argparse
import datetime
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))
sys.path.insert(0, str(ROOT_DIR / "src"))

from src.market_context_reporter import MarketContextReportGenerator


def main() -> None:
    parser = argparse.ArgumentParser(description="통합형 외부 시장 환경 + 봇 대응 복기 리포트 생성기")
    parser.add_argument("--start", help="시작 시각 (YYYY-MM-DD_HH:MM:SS)")
    parser.add_argument("--end", help="종료 시각 (YYYY-MM-DD_HH:MM:SS)")
    parser.add_argument(
        "--exchange",
        default=None,
        help="분석 대상 거래소 (예: upbit, bithumb, bithumb,upbit). 미지정 시 ENABLED_EXCHANGES 환경변수 사용",
    )
    args = parser.parse_args()

    start_dt = datetime.datetime.strptime(args.start, "%Y-%m-%d_%H:%M:%S") if args.start else None
    end_dt = datetime.datetime.strptime(args.end, "%Y-%m-%d_%H:%M:%S") if args.end else None
    enabled_exchanges = (
        [x.strip().lower() for x in args.exchange.split(",") if x.strip()]
        if args.exchange
        else None
    )

    print("🚀 통합형 외부 시장 환경 + 봇 대응 복기 리포트 생성 시작...")
    generator = MarketContextReportGenerator(enabled_exchanges=enabled_exchanges)
    outcome = generator.generate(start_dt=start_dt, end_dt=end_dt)

    if outcome.success:
        print("✅ 리포트 생성 성공!")
        print(f"• 공급자: {outcome.used_provider} (모델: {outcome.used_model})")
        print(f"• 저장 경로: {outcome.report_filepath}")
    else:
        print(f"❌ 리포트 생성 실패: {outcome.error_message}")
        sys.exit(1)


if __name__ == "__main__":
    main()
