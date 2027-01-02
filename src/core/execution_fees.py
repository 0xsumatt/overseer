"""Public perpetual taker fees, in basis points; None means not safely known.

Static estimates exclude funding, liquidation, builder/integrator charges and
referral or promotional discounts. Rates are strings to preserve decimal
arithmetic in callers. `label` names the product, shown as a tooltip; venue
names come from `core.symbols.VENUE_NAMES`. `tier_basis` says what sets a
venue's tier, and each tier's `label` stays short, its threshold in brackets,
because the fee settings menus show it. `notes` record, for whoever next
checks `source_url`, what was assumed and why; pages never show them, only
link to the source, so readers see the venue's current page rather than a
copy that can go stale.

A tier's `taker_bps` applies to every market unless `class_taker_bps` gives an
asset class (commodity, index, equity) its own rate, as venues with a separate
traditional-asset schedule do. `funding_spread`, where set, is the share of
every funding payment the venue keeps from each side: the payer pays
(1 + spread) times the payment and the receiver gets (1 - spread) times it.
`market_fee_factor` marks a venue whose markets each scale the tier's rate by
their own live settings (HIP-3 growth mode and deployer fee scale); without
that market's factor its fee is unknown.

`discount` links a venue to a token discount in DISCOUNT_PROGRAMS: staking the
venue's token, or paying fees in it. The chosen level takes its percentage off
the tier's rate, on the listed `tiers` only where given, then rounds up to
`round_up_bps` where the venue rounds. One program can serve several venues,
as HYPE staking does Hyperliquid and its HIP-3 markets.
"""
from __future__ import annotations

from decimal import ROUND_CEILING, Decimal

TRADITIONAL_CLASSES = ("commodity", "index", "equity")


def _traditional(bps: str) -> dict[str, str]:
    """One rate for every traditional asset class."""
    return dict.fromkeys(TRADITIONAL_CLASSES, bps)


# Twice Hyperliquid's validator-operated rates, on every HIP-3 deployer's markets.
_HIP3_TIERS = [
    {"id": "0", "label": "Tier 0 (base)", "taker_bps": "9.0"},
    {"id": "1", "label": "Tier 1 (over $5M)", "taker_bps": "8.0"},
    {"id": "2", "label": "Tier 2 (over $25M)", "taker_bps": "7.0"},
    {"id": "3", "label": "Tier 3 (over $100M)", "taker_bps": "6.0"},
    {"id": "4", "label": "Tier 4 (over $500M)", "taker_bps": "5.6"},
    {"id": "5", "label": "Tier 5 (over $2B)", "taker_bps": "5.2"},
    {"id": "6", "label": "Tier 6 (over $7B)", "taker_bps": "4.8"},
]

FEE_SCHEDULES = {
    "binance_perp": {
        "label": "Binance USD-M (USDT)",
        "default_tier": "vip_0",
        "tier_basis": "30-day futures volume and BNB held",
        "source_url": "https://www.binance.com/en/fee/futureFee",
        "checked_at": "2026-10-12",
        "discount": {"program": "bnb_fees"},
        "notes": [
            "Standard USDT-margined perpetual taker column for crypto; not spot, COIN-M or USDC promotions.",
            "TradFi perpetuals (commodities and equities) pay Binance's TradFi rate: 20% off the standard taker rate for Regular to VIP 3 and 50% off for VIP 4 to 9, a promotion running from 2026-03-31 until further notice (https://www.binance.com/en/support/announcement/detail/e3424d3a781841eb8b507bc694c0ca3a, checked 2026-11-17).",
            "No referral discount or other promotion assumed; paying fees in BNB is a token discount. BNB balances below are VIP qualification requirements, not fee-payment discounts.",
            "Labels show the 30-day futures-volume AND BNB-balance qualification route. Other Binance VIP programs can also qualify; USD-equivalent volume includes USD-M and COIN-M futures.",
        ],
        "tiers": [
            {"id": "vip_0", "label": "VIP 0 (regular)", "taker_bps": "5.0", "class_taker_bps": _traditional("4.0")},
            {"id": "vip_1", "label": "VIP 1 ($5M+, 5 BNB)", "taker_bps": "5.0", "class_taker_bps": _traditional("4.0")},
            {"id": "vip_2", "label": "VIP 2 ($10M+, 25 BNB)", "taker_bps": "4.0", "class_taker_bps": _traditional("3.2")},
            {"id": "vip_3", "label": "VIP 3 ($50M+, 100 BNB)", "taker_bps": "3.2", "class_taker_bps": _traditional("2.56")},
            {"id": "vip_4", "label": "VIP 4 ($600M+, 500 BNB)", "taker_bps": "3.0", "class_taker_bps": _traditional("1.5")},
            {"id": "vip_5", "label": "VIP 5 ($1B+, 1,000 BNB)", "taker_bps": "2.7", "class_taker_bps": _traditional("1.35")},
            {"id": "vip_6", "label": "VIP 6 ($2.5B+, 1,750 BNB)", "taker_bps": "2.5", "class_taker_bps": _traditional("1.25")},
            {"id": "vip_7", "label": "VIP 7 ($5B+, 3,000 BNB)", "taker_bps": "2.2", "class_taker_bps": _traditional("1.1")},
            {"id": "vip_8", "label": "VIP 8 ($12.5B+, 4,500 BNB)", "taker_bps": "2.0", "class_taker_bps": _traditional("1.0")},
            {"id": "vip_9", "label": "VIP 9 ($25B+, 5,500 BNB)", "taker_bps": "1.7", "class_taker_bps": _traditional("0.85")},
        ],
    },
    "bybit_perp": {
        "label": "Bybit USDT perpetuals",
        "default_tier": "vip_0",
        "tier_basis": "30-day derivatives volume",
        "source_url": "https://www.bybit.com/en/help-center/article/Trading-Fee-Structure",
        "checked_at": "2026-10-12",
        "discount": {"program": "mnt_fees"},
        "notes": [
            "Published base perpetual/futures rates for crypto, not spot, Pre-Market or Innovation Zone rates. Regional and account-specific rates may differ; Bybit directs users to My Fee Rate after identity verification.",
            "TradFi perpetuals (US single-name equities, index ETFs and commodities such as gold, silver and crude oil) pay Bybit's dedicated TradFi schedule from 2026-06-16 (https://announcements.bybit.com/en/article/tradfi-perpetuals-lower-fees-across-all-tiers-bltb196506dada4be39/, checked 2026-11-17).",
            "No referral, promotional or negotiated Pro/market-maker discount assumed; paying fees in MNT is a token discount.",
            "Labels show the 30-day derivatives-volume qualification route; balance, borrowing and other product-volume routes also exist. VIP 4, VIP 5 and Supreme volume qualification requires API trading volume of at most 20%. VIP refreshes daily at 07:00 UTC; subaccounts inherit their main account's tier.",
        ],
        "tiers": [
            {"id": "vip_0", "label": "VIP 0 (non-VIP)", "taker_bps": "5.5", "class_taker_bps": _traditional("2.75")},
            {"id": "vip_1", "label": "VIP 1 ($10M+)", "taker_bps": "4.0", "class_taker_bps": _traditional("2.0")},
            {"id": "vip_2", "label": "VIP 2 ($25M+)", "taker_bps": "3.75", "class_taker_bps": _traditional("1.87")},
            {"id": "vip_3", "label": "VIP 3 ($50M+)", "taker_bps": "3.5", "class_taker_bps": _traditional("1.75")},
            {"id": "vip_4", "label": "VIP 4 ($100M+)", "taker_bps": "3.2", "class_taker_bps": _traditional("1.6")},
            {"id": "vip_5", "label": "VIP 5 ($250M+)", "taker_bps": "3.2", "class_taker_bps": _traditional("1.6")},
            {"id": "supreme_vip", "label": "Supreme VIP ($500M+)", "taker_bps": "3.0", "class_taker_bps": _traditional("1.5")},
        ],
    },
    "hyperliquid": {
        "label": "Hyperliquid native perpetuals",
        "default_tier": "0",
        "tier_basis": "14-day weighted volume",
        "source_url": "https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees",
        "checked_at": "2026-10-12",
        "discount": {"program": "hype_staking", "round_up_bps": "0.01"},
        "notes": [
            "Validator-operated perpetual base rates only; HIP-3 deployer markets use additional market-specific multipliers and must not inherit these all-in rates.",
            "14-day weighted volume = perpetual volume + 2 * spot volume; evaluated daily in UTC. Subaccount volume aggregates with the master account; vault volume is separate.",
            "No referral discount, aligned-quote discount, growth-mode discount or builder charge assumed; HYPE staking is a token discount. Aligned quote assets can reduce protocol taker fees by 20%.",
        ],
        "tiers": [
            {"id": "0", "label": "Tier 0 (base)", "taker_bps": "4.5"},
            {"id": "1", "label": "Tier 1 (over $5M)", "taker_bps": "4.0"},
            {"id": "2", "label": "Tier 2 (over $25M)", "taker_bps": "3.5"},
            {"id": "3", "label": "Tier 3 (over $100M)", "taker_bps": "3.0"},
            {"id": "4", "label": "Tier 4 (over $500M)", "taker_bps": "2.8"},
            {"id": "5", "label": "Tier 5 (over $2B)", "taker_bps": "2.6"},
            {"id": "6", "label": "Tier 6 (over $7B)", "taker_bps": "2.4"},
        ],
    },
    "hyperliquid_xyz": {
        "label": "trade[XYZ] (HIP-3 on Hyperliquid)",
        "default_tier": "0",
        "tier_basis": "Hyperliquid's 14-day weighted volume",
        "source_url": "https://docs.trade.xyz/perp-mechanics/fees",
        "checked_at": "2026-12-06",
        "market_fee_factor": True,
        # Hyperliquid rounds the discounted validator rate up to 0.01 bps, then
        # the deployer doubles it: trade[XYZ]'s Silver Tier 0 is 7.66, not 7.65.
        "discount": {"program": "hype_staking", "round_up_bps": "0.02"},
        "notes": [
            "Standard rates: twice Hyperliquid's validator-operated perpetual rates on every HIP-3 asset, half to Hyperliquid and half to trade[XYZ]. Tiers follow Hyperliquid's 14-day weighted volume, assessed daily in UTC; one tier covers perps, HIP-3 perps and spot.",
            "Growth mode cuts a market's fee by 90% (0.9 bps taker at Tier 0). It never covers crypto, crypto baskets or vehicles such as MSTR, or gold. Each market's growth mode and deployer fee scale come from Hyperliquid's market metadata with every capture, so a market's rate is what applies to it today.",
            "HYPE staking discounts apply before growth mode; aligned-quote discounts are not assumed.",
        ],
        "tiers": _HIP3_TIERS,
    },
    "hyperliquid_io": {
        "label": "Entropy (HIP-3 on Hyperliquid)",
        "default_tier": "0",
        "tier_basis": "Hyperliquid's 14-day weighted volume",
        "source_url": "https://docs.entropy.io/index-perp-mechanics/fees-1",
        "checked_at": "2026-12-26",
        "market_fee_factor": True,
        "discount": {"program": "hype_staking", "round_up_bps": "0.02"},
        "notes": [
            "Standard rates: twice Hyperliquid's validator-operated perpetual rates, half to Hyperliquid and half to Entropy. Volume tiers and HYPE staking discounts apply as on Hyperliquid.",
            "Growth mode cuts a market's fee by 90% (0.9 bps taker at Tier 0). Each market's growth mode and deployer fee scale come from Hyperliquid's market metadata with every capture, so a market's rate is what applies to it today.",
        ],
        "tiers": _HIP3_TIERS,
    },
    "lighter": {
        "label": "Lighter",
        "default_tier": "standard",
        "tier_basis": "Account type",
        "source_url": "https://docs.lighter.xyz/trading/trading-fees",
        "checked_at": "2026-10-12",
        "discount": {"program": "lit_staking", "tiers": ["premium"]},
        "notes": [
            "Standard is the documented default account type with zero trading fees across perpetual and spot markets, not a maker rebate. Plus and Premium are opt-in account types, not volume VIP levels.",
            "One schedule for crypto and traditional-asset perpetuals alike (checked 2026-11-17).",
            "Premium's rate is the published unstaked rate; staking LIT lowers it (a token discount), but not Standard's or Plus's. No fee credits assumed.",
            "Standard and Plus taker latency is 300 ms; Premium is 140 ms. Account types have different API quotas and maker/cancel latencies; this snapshot estimator does not model those delays.",
        ],
        "tiers": [
            {"id": "standard", "label": "Standard", "taker_bps": "0"},
            {"id": "premium", "label": "Premium", "taker_bps": "2.8"},
            {"id": "plus", "label": "Plus", "taker_bps": "0.5"},
        ],
    },
    "extended": {
        "label": "Extended",
        "default_tier": "1",
        "tier_basis": "30-day volume, all markets",
        "source_url": "https://docs.extended.exchange/extended-resources/trading/trading-fees-and-rebates",
        "checked_at": "2026-12-06",
        "discount": {"program": "xten_league", "round_up_bps": "0.01"},
        "notes": [
            "Volume tiers from 30-day maker plus taker volume across all sub-accounts and every market category: crypto perpetuals, RWA perpetuals and spot share one schedule. Tier rates are the no-stake taker column.",
            "RWA perpetuals (commodities, indices and equities) have their own, lower table. Makers pay 0%; maker-share rebates are not taker discounts.",
            "The 10% referral discount (first $25M or 30 days) and the pay-in-XTEN discount (not live) are not assumed; XTEN staking League discounts are a token discount. Final rates are rounded up to four decimal places of a percent.",
            "Builder/integrator fees, if applicable, are additional and excluded.",
        ],
        "tiers": [
            {"id": "1", "label": "Tier 1 (under $5M)", "taker_bps": "3.5", "class_taker_bps": _traditional("1.5")},
            {"id": "2", "label": "Tier 2 ($5M+)", "taker_bps": "3.0", "class_taker_bps": _traditional("1.2")},
            {"id": "3", "label": "Tier 3 ($25M+)", "taker_bps": "2.7", "class_taker_bps": _traditional("1.0")},
            {"id": "4", "label": "Tier 4 ($100M+)", "taker_bps": "2.5", "class_taker_bps": _traditional("0.95")},
            {"id": "5", "label": "Tier 5 ($250M+)", "taker_bps": "2.3", "class_taker_bps": _traditional("0.9")},
            {"id": "6", "label": "Tier 6 ($750M+)", "taker_bps": "2.1", "class_taker_bps": _traditional("0.85")},
        ],
    },
    "rise": {
        "label": "RISEx",
        "default_tier": "1",
        "tier_basis": "14-day volume",
        "source_url": "https://docs.risechain.com/docs/risex/trading/fees",
        "checked_at": "2026-10-27",
        "notes": [
            "Published rolling 14-day volume tiers; the taker rate is used. RISEx has no maker rebate program.",
            "The schedule does not name its traditional-asset markets and publishes no separate rate for them, so it is applied to them unchanged (checked 2026-11-17).",
            "Market makers can be offered trial tiers, and builder fees may add to actual charges. The authenticated GET /v1/user/fees lookup (JWT, caller-scoped) is not used, so your own tier is chosen here, not read.",
        ],
        "tiers": [
            {"id": "1", "label": "Tier 1 (under $5M)", "taker_bps": "3.0"},
            {"id": "2", "label": "Tier 2 ($5M+)", "taker_bps": "2.5"},
            {"id": "3", "label": "Tier 3 ($25M+)", "taker_bps": "2.1"},
            {"id": "4", "label": "Tier 4 ($100M+)", "taker_bps": "1.7"},
            {"id": "5", "label": "Tier 5 ($500M+)", "taker_bps": "1.55"},
            {"id": "6", "label": "Tier 6 ($1B+)", "taker_bps": "1.5"},
        ],
    },
    "bullet": {
        "label": "Bullet",
        "default_tier": "base",
        "tier_basis": "One rate for everyone",
        "source_url": "https://docs.bullet.xyz/exchange/trading/fees",
        "checked_at": "2026-11-17",
        "funding_spread": "0.05",
        "notes": [
            "Zero maker and taker fees on every market; no volume tiers.",
            "Bullet keeps 5% of every hourly funding payment from each side: the payer pays 105% of it and the receiver gets 95%. Holds include this spread; published funding rates are gross.",
        ],
        "tiers": [
            {"id": "base", "label": "All accounts", "taker_bps": "0"},
        ],
    },
    "bulk": {
        "label": "BULK",
        "default_tier": "1",
        "tier_basis": "14-day volume",
        "source_url": "https://docs.bulk.trade/bulk-exchange/fees",
        "checked_at": "2026-10-12",
        "notes": [
            "Published taker tiers are identical in Genesis Liquidity Phase 1 and Public Fee Phase 2; only maker rates change. No maker rebates, Alpha rewards, referral or builder discounts assumed.",
            "Verified active mainnet policy at https://mainnet-api1.bulk.trade/api/v1/feeState: 14-day window, the listed taker rates and no scheduled changes at verification time. Future policy/instrument overrides can change these static rates.",
            "TradFi markets pay one flat 1.5 bps taker rate at every volume while BULK is in Growth Mode, which has no published end; feeState lists it as an override on each TradFi instrument (checked 2026-11-17).",
            "Qualification uses trailing 14 completed UTC days of executed USD notional, aggregated across the main account and subaccounts; thresholds are inclusive. Current-day volume affects tiers only after the next 00:00 UTC cutoff.",
        ],
        "tiers": [
            {"id": "1", "label": "Tier 1 (under $1M)", "taker_bps": "3.5", "class_taker_bps": _traditional("1.5")},
            {"id": "2", "label": "Tier 2 ($1M+)", "taker_bps": "3.3", "class_taker_bps": _traditional("1.5")},
            {"id": "3", "label": "Tier 3 ($10M+)", "taker_bps": "3.0", "class_taker_bps": _traditional("1.5")},
            {"id": "4", "label": "Tier 4 ($50M+)", "taker_bps": "2.8", "class_taker_bps": _traditional("1.5")},
            {"id": "5", "label": "Tier 5 ($150M+)", "taker_bps": "2.6", "class_taker_bps": _traditional("1.5")},
            {"id": "6", "label": "Tier 6 ($500M+)", "taker_bps": "2.4", "class_taker_bps": _traditional("1.5")},
            {"id": "7", "label": "Tier 7 ($1.5B+)", "taker_bps": "2.3", "class_taker_bps": _traditional("1.5")},
            {"id": "8", "label": "Tier 8 ($4B+)", "taker_bps": "2.2", "class_taker_bps": _traditional("1.5")},
        ],
    },
    "phoenix": {
        "label": "Phoenix",
        "default_tier": "base",
        "tier_basis": "One rate for everyone",
        "source_url": "https://docs.phoenix.trade/phoenix/matching-engine/fees",
        "checked_at": "2026-11-17",
        "notes": [
            "One published taker rate for crypto, commodity and equity perpetuals, matching the takerFee its markets API publishes per market; FX perpetuals pay a tenth of it. No volume tiers.",
            "No referral discount assumed; Flight builder fees add to the exchange fee and are excluded.",
        ],
        "tiers": [
            {"id": "base", "label": "All accounts", "taker_bps": "3.5"},
        ],
    },
    "qfex": {
        "label": "QFEX",
        "default_tier": "tier_5",
        "tier_basis": "30-day effective volume",
        "source_url": "https://docs.qfex.com/qfex/fees",
        "checked_at": "2026-11-17",
        "notes": [
            "Taker rates by asset class, on trailing 30-day effective volume = 2 × commodities + 2 × indices + 5 × single-stock volume. QFEX lists no crypto.",
            "Accounts that had deposited by 24 August 2026 pay the lowest tier for life on listed products, including US100, NVDA, MU, CRCL, META, GOOGL, AAPL, MSFT and MSTR (1.5 bps equities, 0.6 bps indices); choose Tier 1 to price those.",
            "Referral rewards and builder-code charges are excluded.",
        ],
        "tiers": [
            {"id": "tier_5", "label": "Tier 5 (under $2M)", "taker_bps": None,
             "class_taker_bps": {"commodity": "5.0", "index": "5.0", "equity": "10.0"}},
            {"id": "tier_4", "label": "Tier 4 ($2M+)", "taker_bps": None,
             "class_taker_bps": {"commodity": "4.0", "index": "4.0", "equity": "8.0"}},
            {"id": "tier_3", "label": "Tier 3 ($10M+)", "taker_bps": None,
             "class_taker_bps": {"commodity": "2.0", "index": "2.0", "equity": "5.0"}},
            {"id": "tier_2", "label": "Tier 2 ($100M+)", "taker_bps": None,
             "class_taker_bps": {"commodity": "1.0", "index": "1.0", "equity": "2.0"}},
            {"id": "tier_1", "label": "Tier 1 ($400M+)", "taker_bps": None,
             "class_taker_bps": {"commodity": "0.6", "index": "0.6", "equity": "1.5"}},
        ],
    },
    "backpack": {
        "label": "Backpack",
        "default_tier": "tier_1",
        "tier_basis": "30-day futures volume",
        "source_url": "https://support.backpack.exchange/exchange/trading/trading-fees",
        "checked_at": "2026-12-26",
        "notes": [
            "One published futures schedule; no separate rate is published for stock perpetuals.",
            "Taker orders wait 100 ms before they match, so the book can move first.",
            "No referral discount assumed.",
        ],
        "tiers": [
            {"id": "tier_1", "label": "Tier 1 (under $500K)", "taker_bps": "5.0"},
            {"id": "tier_2", "label": "Tier 2 ($500K+)", "taker_bps": "4.5"},
            {"id": "tier_3", "label": "Tier 3 ($1M+)", "taker_bps": "4.0"},
            {"id": "tier_4", "label": "Tier 4 ($5M+)", "taker_bps": "3.5"},
            {"id": "tier_5", "label": "Tier 5 ($10M+)", "taker_bps": "3.0"},
            {"id": "tier_6", "label": "Tier 6 ($25M+)", "taker_bps": "2.8"},
            {"id": "vip_1", "label": "VIP 1 ($50M+)", "taker_bps": "2.6"},
            {"id": "vip_2", "label": "VIP 2 ($100M+)", "taker_bps": "2.4"},
            {"id": "vip_3", "label": "VIP 3 ($150M+)", "taker_bps": "2.2"},
            {"id": "vip_4", "label": "VIP 4 ($200M+)", "taker_bps": "2.0"},
            {"id": "vip_5", "label": "VIP 5 ($300M+)", "taker_bps": "1.8"},
        ],
    },
}

# Token discounts, each chosen once however many venues it serves. A level's
# `discount_pct` comes off the chosen tier's rate; `applies` says where, for
# the page. Every program's default level is no discount.
DISCOUNT_PROGRAMS = {
    "bnb_fees": {
        "label": "BNB fee payment",
        "applies": "Binance, crypto and TradFi perpetuals",
        "default_level": "none",
        "source_url": "https://www.binance.com/en/support/faq/detail/98488a516eb84e3eb34605683dffd554",
        "checked_at": "2026-12-06",
        "notes": [
            "Paying USD-M futures fees in BNB takes 10% off the taker rate, TradFi perpetuals included (https://www.binance.com/en/support/announcement/detail/e3424d3a781841eb8b507bc694c0ca3a).",
            "Needs BNB in the USD-M Futures wallet with BNB fee payment on; a fee the balance cannot cover is charged in USDT, undiscounted.",
        ],
        "levels": [
            {"id": "none", "label": "Fees in USDT", "discount_pct": "0"},
            {"id": "bnb", "label": "Fees in BNB", "discount_pct": "10"},
        ],
    },
    "mnt_fees": {
        "label": "MNT fee payment",
        "applies": "Bybit perpetuals, not API orders",
        "default_level": "none",
        "source_url": "https://www.bybit.com/en/help-center/article/Introduction-to-the-MNT-Program",
        "checked_at": "2026-12-06",
        "notes": [
            "Paying futures fees in MNT takes 10% off the VIP rate on USDT and USDC perpetuals and expiry futures.",
            "Needs Using MNT for fee discount switched on and MNT in the Unified Trading Account; a fee the balance cannot cover is charged undiscounted. Not available to API orders, Pro-tier users, market makers, trading bots or copy trading.",
        ],
        "levels": [
            {"id": "none", "label": "Fees in USDT", "discount_pct": "0"},
            {"id": "mnt", "label": "Fees in MNT", "discount_pct": "10"},
        ],
    },
    "hype_staking": {
        "label": "HYPE staking",
        "applies": "Hyperliquid and trade[XYZ]",
        "default_level": "none",
        "source_url": "https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees",
        "checked_at": "2026-12-06",
        "notes": [
            "Staked HYPE takes 5% (Wood) to 40% (Diamond) off every Hyperliquid perpetual fee, HIP-3 markets such as trade[XYZ]'s included (https://docs.trade.xyz/perp-mechanics/fees); growth mode applies on top.",
            "Discounted rates are rounded up to 0.01 bps before a HIP-3 deployer's multiplier, as trade[XYZ]'s staking table shows.",
        ],
        "levels": [
            {"id": "none", "label": "No HYPE staked", "discount_pct": "0"},
            {"id": "wood", "label": "Wood (>10)", "discount_pct": "5"},
            {"id": "bronze", "label": "Bronze (>100)", "discount_pct": "10"},
            {"id": "silver", "label": "Silver (>1k)", "discount_pct": "15"},
            {"id": "gold", "label": "Gold (>10k)", "discount_pct": "20"},
            {"id": "platinum", "label": "Platinum (>100k)", "discount_pct": "30"},
            {"id": "diamond", "label": "Diamond (>500k)", "discount_pct": "40"},
        ],
    },
    "lit_staking": {
        "label": "LIT staking",
        "applies": "Lighter Premium accounts only",
        "default_level": "none",
        "source_url": "https://docs.lighter.xyz/trading/trading-fees",
        "checked_at": "2026-12-06",
        "notes": [
            "Staked LIT takes 2.5% (1,000 LIT) to 30% (500,000 LIT) off Premium fees: 2.8 bps taker unstaked down to 1.96. Standard and Plus accounts get no staking discount.",
            "The stake counts across the main account and its sub-accounts.",
        ],
        "levels": [
            {"id": "none", "label": "No LIT staked", "discount_pct": "0"},
            {"id": "1000", "label": "1k LIT", "discount_pct": "2.5"},
            {"id": "3000", "label": "3k LIT", "discount_pct": "5"},
            {"id": "10000", "label": "10k LIT", "discount_pct": "10"},
            {"id": "30000", "label": "30k LIT", "discount_pct": "15"},
            {"id": "100000", "label": "100k LIT", "discount_pct": "20"},
            {"id": "300000", "label": "300k LIT", "discount_pct": "25"},
            {"id": "500000", "label": "500k LIT", "discount_pct": "30"},
        ],
    },
    "xten_league": {
        "label": "XTEN League",
        "applies": "Extended, crypto and RWA perpetuals",
        "default_level": "none",
        "source_url": "https://docs.extended.exchange/extended-resources/trading/trading-fees-and-rebates",
        "checked_at": "2026-12-06",
        "notes": [
            "Staked XTEN sets a League that takes 5% (Pawn) to 30% (King) off the volume tier's fee, rounded up to 0.01 bps as Extended's published tables are.",
            "The 10% referral discount and the pay-in-XTEN discount (not live) are not assumed.",
        ],
        "levels": [
            {"id": "none", "label": "No XTEN staked", "discount_pct": "0"},
            {"id": "pawn", "label": "Pawn (500)", "discount_pct": "5"},
            {"id": "knight", "label": "Knight (5k)", "discount_pct": "10"},
            {"id": "rook", "label": "Rook (50k)", "discount_pct": "15"},
            {"id": "queen", "label": "Queen (500k)", "discount_pct": "20"},
            {"id": "king", "label": "King (5M)", "discount_pct": "30"},
        ],
    },
}


def execution_listings(registry, asset: str) -> dict[str, str]:
    """Venue -> native symbol for every compared venue listing the asset.

    A venue is compared when it has a fee schedule; order follows the schedules.
    """
    available = registry.listings(asset)
    return {venue: available[venue] for venue in FEE_SCHEDULES if venue in available}


def selected_tiers(requested: dict[str, str]) -> dict[str, dict]:
    """Each venue's chosen tier, defaulting to its base tier.

    Raises ValueError for unknown venues or tiers.
    """
    if not isinstance(requested, dict) or requested.keys() - FEE_SCHEDULES.keys():
        raise ValueError("Fee selections must use supported venue IDs.")
    selected = {}
    for venue, schedule in FEE_SCHEDULES.items():
        tier_id = requested.get(venue, schedule["default_tier"])
        tier = next((tier for tier in schedule["tiers"] if tier["id"] == tier_id), None)
        if tier is None:
            raise ValueError(f"Unknown fee tier for {schedule['label']}.")
        selected[venue] = tier
    return selected


def selected_discounts(requested: dict[str, str]) -> dict[str, dict]:
    """Each token discount program's chosen level, defaulting to none.

    Raises ValueError for unknown programs or levels.
    """
    if not isinstance(requested, dict) or requested.keys() - DISCOUNT_PROGRAMS.keys():
        raise ValueError("Discount selections must use supported program IDs.")
    selected = {}
    for program_id, program in DISCOUNT_PROGRAMS.items():
        level_id = requested.get(program_id, program["default_level"])
        level = next((level for level in program["levels"] if level["id"] == level_id), None)
        if level is None:
            raise ValueError(f"Unknown {program['label']} level.")
        selected[program_id] = level
    return selected


def applied_discount(venue: str, tier: dict, discounts: dict[str, dict]) -> dict | None:
    """The chosen token discount that lowers this venue's rate at this tier,
    as {label, level, level_label, discount_pct}, or None."""
    link = FEE_SCHEDULES[venue].get("discount")
    if link is None or ("tiers" in link and tier["id"] not in link["tiers"]):
        return None
    level = discounts.get(link["program"])
    if level is None or not Decimal(level["discount_pct"]):
        return None
    return {"label": DISCOUNT_PROGRAMS[link["program"]]["label"], "level": level["id"],
            "level_label": level["label"], "discount_pct": level["discount_pct"]}


def taker_bps(tier: dict, asset_class: str) -> str | None:
    """A tier's taker rate for one asset class: the class's own rate where the
    venue publishes one, otherwise the tier's rate for every market."""
    rates = tier.get("class_taker_bps", {})
    return rates[asset_class] if asset_class in rates else tier["taker_bps"]


def hip3_fee_factor(deployer_fee_scale: str | Decimal, growth_mode: bool) -> Decimal:
    """A HIP-3 market's fee relative to its deployer's standard (scale 1) rates.
    Hyperliquid charges validator rates times 1 + s below fee scale 1 and 2s
    from it, and a tenth of that in growth mode."""
    scale = Decimal(deployer_fee_scale)
    multiplier = 1 + scale if scale < 1 else 2 * scale
    return multiplier / 2 * (Decimal("0.1") if growth_mode else 1)


def account_taker_bps(venue: str, tier: dict, asset_class: str,
                      discounts: dict[str, dict]) -> str | None:
    """A tier's rate for one asset class after the account's token discount,
    rounded up as the venue rounds."""
    rate = taker_bps(tier, asset_class)
    discount = applied_discount(venue, tier, discounts)
    if rate is None or discount is None:
        return rate
    discounted = Decimal(rate) * (100 - Decimal(discount["discount_pct"])) / 100
    unit = FEE_SCHEDULES[venue]["discount"].get("round_up_bps")
    if unit is not None:
        discounted = (discounted / Decimal(unit)).to_integral_value(ROUND_CEILING) * Decimal(unit)
    return str(discounted)


def market_taker_bps(venue: str, tier: dict, asset_class: str,
                     fee_factor: Decimal | None, discounts: dict[str, dict]) -> str | None:
    """The taker rate one market pays: the account's rate, scaled by the
    market's own factor where the venue's markets differ (unknown without it)."""
    rate = account_taker_bps(venue, tier, asset_class, discounts)
    if rate is None or not FEE_SCHEDULES[venue].get("market_fee_factor"):
        return rate
    return None if fee_factor is None else str(Decimal(rate) * fee_factor)


def funding_spread(venue: str) -> str:
    """The share of each funding payment the venue keeps from either side."""
    return FEE_SCHEDULES.get(venue, {}).get("funding_spread", "0")
