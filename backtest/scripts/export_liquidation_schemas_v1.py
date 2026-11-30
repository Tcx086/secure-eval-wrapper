"""Write the public JSON schema counterparts of the authoritative Arrow schemas."""
import json
from pathlib import Path
from backtest.discovery.data.liquidation_facts_v1 import SCHEMAS, TIMES

ROOT = Path(__file__).resolve().parents[2]
DECIMALS = set('price quantity_native quantity_base notional_quote mark_price index_price native_order_price native_order_quantity native_last_filled_quantity open_interest_native open_interest_base open_interest_quote_value single_side_open_interest single_side_open_interest_value funding_rate funding_interval premium_or_basis'.split())
for version, schema in SCHEMAS.items():
    properties = {}
    for field in schema:
        spec = {'type':['integer','null']} if field.name in TIMES else {'type':['string','null']}
        if field.name in DECIMALS:
            spec['pattern'] = r'^-?\d+(?:\.\d+)?$'
            spec['description'] = 'Exact venue-native decimal string or exact decimal product; never a JSON float.'
        properties[field.name] = spec
    properties['schema_version'] = {'const':version}
    properties['venue'] = {'enum':['binance','okx','bybit']}
    properties['market_type'] = {'const':'perp'}
    properties['instrument'] = {'enum':['BTCUSDT','ETHUSDT']}
    properties['identity_strength'] = {'enum':['NATIVE_ID','SEQUENCE','COMPOSITE','WEAK']}
    properties['source_coverage'] = {'enum':['FULL_AS_DOCUMENTED','AGGREGATED','SAMPLED','RATE_LIMITED','UNKNOWN']}
    properties['source_availability'] = {'enum':['AVAILABLE','SOURCE_LIMITED','SOURCE_UNAVAILABLE']}
    properties['source_method'] = {'enum':['WS','REST_POLL']}
    properties['normalization_status'] = {'enum':['NORMALIZED','PARTIAL']}
    if version == 'LiquidationFactV1':
        properties['execution_side'] = {'enum':['BUY','SELL','UNKNOWN']}
        properties['liquidated_position_side'] = {'enum':['LONG','SHORT','UNKNOWN']}
    result = {'$schema':'https://json-schema.org/draft/2020-12/schema', 'title':version,'type':'object',
              'additionalProperties':False,'required':schema.names,'properties':properties}
    name = 'liquidation-fact-v1' if version == 'LiquidationFactV1' else 'derivative-state-fact-v1'
    (ROOT/'runtime/schemas'/f'{name}.schema.json').write_text(json.dumps(result,indent=2)+'\n',encoding='utf-8')
