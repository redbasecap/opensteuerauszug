import os
import tempfile
from decimal import Decimal
from opensteuerauszug.importers.schwab.position_extractor import PositionExtractor
from opensteuerauszug.model.position import SecurityPosition

SAMPLE_CSV = (
    '"Positions for account Individual ...178 as of 12:33 PM ET, 2025/05/04","","","","","","","","","","","","","","","",""\n'
    '"","","","","","","","","","","","","","","","",""\n'
    '"Symbol","Description","Qty (Quantity)","Price","Price Chng $ (Price Change $)","Price Chng % (Price Change %)","Mkt Val (Market Value)","Day Chng $ (Day Change $)","Day Chng % (Day Change %)","Cost Basis","Gain $ (Gain/Loss $)","Gain % (Gain/Loss %)","Ratings","Reinvest?","Reinvest Capital Gains?","% of Acct (% of Account)","Security Type"\n'
    'AAPL,"Apple Inc.",10,150.00,1.00,0.67,1500.00,10.00,0.67,1000.00,500.00,50.00,,,Yes,10.0,Stock\n'
    'GOOG,"Alphabet Inc.",5,2800.00,10.00,0.36,14000.00,50.00,0.36,12000.00,2000.00,16.67,,,No,90.0,Stock\n'
)

BAD_CSV = 'Not a Schwab positions file\nSymbol,Description\nAAPL,Apple Inc.'


def test_extract_positions_valid():
    with tempfile.NamedTemporaryFile(mode='w+', delete=False, suffix='.csv') as tmp:
        tmp.write(SAMPLE_CSV)
        tmp.flush()
        extractor = PositionExtractor(tmp.name)
        result = extractor.extract_positions()
    os.unlink(tmp.name)
    assert result is not None
    positions, statement_date, depot = result
    assert len(positions) == 2
    (pos1, stock1), (pos2, stock2) = positions
    assert depot == '178'
    assert pos1.depot == '178'
    assert pos2.depot == '178'
    assert isinstance(pos1, SecurityPosition)
    assert isinstance(pos2, SecurityPosition)
    assert pos1.symbol == 'AAPL'
    assert pos2.symbol == 'GOOG'
    assert str(statement_date) == '2025-05-05'
    assert stock1.referenceDate == statement_date
    assert stock2.referenceDate == statement_date
    assert stock1.quotationType == 'PIECE'
    assert stock2.quotationType == 'PIECE'
    assert stock1.quantity == 10
    assert stock2.quantity == 5
    assert stock1.balanceCurrency == 'USD'
    assert stock2.balanceCurrency == 'USD'


def test_asset_type_column_identifies_security_positions():
    csv_content = (
        '"Positions for account Individual ...632 as of 02:19 PM ET, 2026/05/11"\n'
        '\n'
        '"Symbol","Description","Qty (Quantity)","Price","Price Chng $ (Price Change $)","Price Chng % (Price Change %)","Mkt Val (Market Value)","Day Chng $ (Day Change $)","Day Chng % (Day Change %)","Cost Basis","Gain $ (Gain/Loss $)","Gain % (Gain/Loss %)","Reinvest?","Reinvest Capital Gains?","Asset Type"\n'
        '"META","META PLATFORMS INC CLASS CLASS A","111","601.2701","-8.3599","-1.37%","$66,740.98","-$927.95","-1.37%","$76,053.86","-$9,312.88","-12.25%","No","N/A","Equity"\n'
    )
    with tempfile.NamedTemporaryFile(mode='w+', delete=False, suffix='.csv') as tmp:
        tmp.write(csv_content)
        tmp.flush()
        extractor = PositionExtractor(tmp.name)
        result = extractor.extract_positions()
    os.unlink(tmp.name)

    assert result is not None
    positions, statement_date, depot = result
    assert depot == '632'
    assert statement_date.isoformat() == '2026-05-12'
    assert len(positions) == 1
    pos, stock = positions[0]
    assert isinstance(pos, SecurityPosition)
    assert pos.symbol == 'META'
    assert pos.security_type == 'Equity'
    assert stock.quantity == 111


def test_extract_positions_invalid():
    with tempfile.NamedTemporaryFile(mode='w+', delete=False, suffix='.csv') as tmp:
        tmp.write(BAD_CSV)
        tmp.flush()
        extractor = PositionExtractor(tmp.name)
        result = extractor.extract_positions()
    os.unlink(tmp.name)
    assert result is None


def test_security_position_carries_market_value_in_usd():
    """The Mkt Val (USD) for each security row must land on SecurityStock.balance.

    This is the source of the market-value × year-end-FX fallback for securities
    that the OpenFIGI map cannot resolve to an ISIN/Valor: downstream
    MinimalTaxValueCalculator multiplies balance × FX(USD→CHF) at period end.
    """
    with tempfile.NamedTemporaryFile(mode='w+', delete=False, suffix='.csv') as tmp:
        tmp.write(SAMPLE_CSV)
        tmp.flush()
        extractor = PositionExtractor(tmp.name)
        result = extractor.extract_positions()
    os.unlink(tmp.name)
    assert result is not None
    positions, _statement_date, _depot = result
    (_pos1, stock1), (_pos2, stock2) = positions
    assert stock1.balance == Decimal('1500.00')
    assert stock2.balance == Decimal('14000.00')


def test_security_position_omits_balance_when_market_value_missing():
    """When Mkt Val is blank/unparseable the balance must stay unset.

    Falling back to Decimal('0') here would silently zero out the security on
    the report rather than letting downstream calculators decide what to do.
    """
    csv_content = (
        '"Positions for account Individual ...178 as of 12:33 PM ET, 2025/05/04"\n'
        '\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Security Type"\n'
        'AAPL,"Apple Inc.",10,150.00,,Stock\n'
    )
    with tempfile.NamedTemporaryFile(mode='w+', delete=False, suffix='.csv') as tmp:
        tmp.write(csv_content)
        tmp.flush()
        extractor = PositionExtractor(tmp.name)
        result = extractor.extract_positions()
    os.unlink(tmp.name)
    assert result is not None
    positions, _statement_date, _depot = result
    assert len(positions) == 1
    _pos, stock = positions[0]
    assert stock.balance is None
