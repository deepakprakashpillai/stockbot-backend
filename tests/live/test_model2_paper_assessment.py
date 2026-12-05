from decimal import Decimal

from scripts.assess_model2_paper import AssessmentEvidence, PairedTrade, assess


def test_assessment_applies_exact_partner_boundaries_and_reports_late_exits() -> None:
    pairs = {
        str(i): PairedTrade(
            paper_entry_credit_points=Decimal(18),
            backtest_entry_credit_points=Decimal(20),
            paper_exit_debit_points=Decimal(7 if i < 6 else 33),
            backtest_exit_debit_points=Decimal(5 if i < 6 else 30),
            paper_net_pnl_inr=Decimal(50),
            backtest_net_pnl_inr=Decimal(350),
        )
        for i in range(12)
    }
    entries = {str(i): i < 12 for i in range(13)}
    exits = {str(i): Decimal(60 if i < 11 else 300) for i in range(12)}
    evidence = AssessmentEvidence(
        entry_signals=entries, exit_delay_seconds=exits, paired_trades=pairs
    )
    result = assess(evidence)
    assert result["passed"] is True
    assert result["mean_exit_cost_allowance_points"] == Decimal("2.5")
    assert result["mean_paper_minus_backtest_pnl_inr"] == Decimal(-300)

    delayed = evidence.model_copy(
        update={"exit_delay_seconds": exits | {"11": Decimal("300.000001"), "missing": None}}
    )
    result = assess(delayed)
    assert result["passed"] is False
    assert result["late_exit_ids"] == ["11"]
    assert result["unfilled_exit_ids"] == ["missing"]
