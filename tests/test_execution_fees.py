from decimal import Decimal

import pytest

from core.execution_fees import market_taker_bps, selected_discounts, selected_tiers

D = Decimal


def rate(venue, tier, asset_class, levels, factor=D(1)):
    """The rate one market pays at a chosen tier and discount levels; the
    factor counts only where a venue's markets scale their rate."""
    return D(market_taker_bps(venue, selected_tiers({venue: tier})[venue], asset_class, factor,
                              selected_discounts(levels)))


@pytest.mark.parametrize("venue,tier,asset_class,levels,published", [
    # Extended rounds up to 0.0001%: Tier 1 Pawn 0.0333%, Tier 3 Rook 0.0230%,
    # RWA Tier 4 Pawn 0.0091%, RWA Tier 6 King 0.0060%.
    ("extended", "1", "crypto", {"xten_league": "pawn"}, "3.33"),
    ("extended", "3", "crypto", {"xten_league": "rook"}, "2.30"),
    ("extended", "4", "equity", {"xten_league": "pawn"}, "0.91"),
    ("extended", "6", "commodity", {"xten_league": "king"}, "0.60"),
    # trade[XYZ]'s staking columns at Tier 0: Wood 0.0856%, Silver 0.0766%, Diamond 0.054%.
    ("hyperliquid_xyz", "0", "equity", {"hype_staking": "wood"}, "8.56"),
    ("hyperliquid_xyz", "0", "equity", {"hype_staking": "silver"}, "7.66"),
    ("hyperliquid_xyz", "0", "equity", {"hype_staking": "diamond"}, "5.40"),
    # Lighter Premium: 0.0273% with 1,000 LIT staked, 0.0196% with 500,000.
    ("lighter", "premium", "crypto", {"lit_staking": "1000"}, "2.73"),
    ("lighter", "premium", "crypto", {"lit_staking": "500000"}, "1.96"),
    # Bybit's MNT rate at VIP 0 is 0.0495%; Binance's BNB rate 0.045%, and its
    # TradFi VIP 3 rate 0.0256% before BNB.
    ("bybit_perp", "vip_0", "crypto", {"mnt_fees": "mnt"}, "4.95"),
    ("binance_perp", "vip_0", "crypto", {"bnb_fees": "bnb"}, "4.5"),
    ("binance_perp", "vip_3", "equity", {"bnb_fees": "bnb"}, "2.304"),
])
def test_discounted_rates_match_each_venues_published_tables(venue, tier, asset_class, levels, published):
    assert rate(venue, tier, asset_class, levels) == D(published)


def test_discounts_apply_only_where_the_venue_grants_them():
    # LIT staking lowers Premium's rate, never Plus's or Standard's.
    assert rate("lighter", "plus", "crypto", {"lit_staking": "500000"}) == D("0.5")
    assert rate("lighter", "standard", "crypto", {"lit_staking": "500000"}) == 0
    # One HYPE stake serves Hyperliquid's own markets and its HIP-3 markets,
    # where growth mode takes its tenth after the discount.
    assert rate("hyperliquid", "0", "crypto", {"hype_staking": "gold"}) == D("3.6")
    assert rate("hyperliquid_xyz", "0", "equity", {"hype_staking": "wood"}, D("0.1")) == D("0.856")
    # Another venue's token discounts nothing here.
    assert rate("bybit_perp", "vip_0", "crypto", {"bnb_fees": "bnb"}) == D("5.5")


@pytest.mark.parametrize("levels", [{"hype_staking": "invented"}, {"unknown_token": "none"}])
def test_unknown_discount_programs_and_levels_are_rejected(levels):
    with pytest.raises(ValueError):
        selected_discounts(levels)
