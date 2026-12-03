// Matching events and option BBOs are separate products from aggregate trades.
export const SYMBOLS = ['BTC', 'ETH'];
export const ENDPOINTS = {
  okx: 'wss://ws.okx.com/ws/v5/business',
  binance: 'wss://fstream.binance.com/public/ws',
  deribit: 'wss://www.deribit.com/ws/api/v2',
};
const positive = v => typeof v === 'string' && /^\d+(\.\d+)?$/.test(v) && Number(v) > 0 && Number.isFinite(Number(v));
const timestamp = v => { const n = Number(v); if (!['number','string'].includes(typeof v) || !Number.isSafeInteger(n) || n <= 0) throw Error('INVALID_TIMESTAMP'); return n; };
const id = v => { if (typeof v === 'number' && !Number.isSafeInteger(v)) throw Error('UNSAFE_ID'); const s=String(v); if (!/^\d+$/.test(s)) throw Error('INVALID_ID'); return s; };
const numberOrNull = v => v === null || v === undefined ? null : typeof v === 'number' && Number.isFinite(v) ? String(v) : (()=>{throw Error('INVALID_QUOTE_NUMBER');})();

export function normalizeTrade(venue, message) {
  if (venue === 'okx') {
    if (message.arg?.channel !== 'trades-all' || !Array.isArray(message.data)) throw Error('WRONG_TRADE_CHANNEL');
    return message.data.map(d => {
      if (!SYMBOLS.some(s=>d.instId === `${s}-USDT-SWAP`) || message.arg.instId !== d.instId || !positive(d.px) || !positive(d.sz) || !['buy','sell'].includes(d.side)) throw Error('INVALID_OKX_TRADE');
      return { product:'MATCH_TRADE', venue, market:'perpetual', instrument_id:d.instId, underlying:d.instId.split('-')[0],
        trade_id:id(d.tradeId), exchange_time_ms:timestamp(d.ts), price:d.px, amount:d.sz, amount_unit:'CONTRACT', price_currency:'USDT',
        taker_side:d.side, source:d.source ?? null, exchange_sequence:d.seqId === undefined ? null : id(d.seqId),
        // tradeId is an identity, not the transport sequence; do not invent seqId.
        source_channel:'trades-all', aggregation:'INDIVIDUAL_MATCH', sequence_continuity_proven:false };
    });
  }
  const d = message.data ?? message;
  // The live futures feed emits zero-price/zero-quantity X=NA events. Retain
  // their wire payload as control evidence, but never count them as executions.
  if(venue==='binance'&&d.e==='trade'&&SYMBOLS.some(s=>d.s===`${s}USDT`)&&(d.st===undefined||d.st===1)
      &&d.X==='NA'&&d.p==='0'&&d.q==='0'){id(d.t);timestamp(d.T);return [];}
  if (venue !== 'binance' || d.e !== 'trade' || !SYMBOLS.some(s=>d.s===`${s}USDT`) || (d.st !== undefined && d.st !== 1)
      || !positive(d.p) || !positive(d.q) || typeof d.m !== 'boolean') throw Error('INVALID_BINANCE_TRADE');
  return [{ product:'MATCH_TRADE', venue, market:'perpetual', instrument_id:d.s, underlying:d.s.slice(0,-4),
    trade_id:id(d.t), exchange_time_ms:timestamp(d.T), exchange_publish_time_ms:timestamp(d.E), price:d.p, amount:d.q,
    amount_unit:'BASE_CURRENCY', price_currency:'USDT', taker_side:d.m ? 'sell' : 'buy', buyer_is_maker:d.m,
    order_type:d.X ?? null, source_channel:`${d.s.toLowerCase()}@trade`, aggregation:'INDIVIDUAL_MATCH',
    exchange_sequence:null, sequence_continuity_proven:false }];
}

export function optionMetadata(d) {
  if (d.kind !== 'option' || !SYMBOLS.includes(d.base_currency) || !d.instrument_name?.startsWith(d.base_currency+'-')
      || !['call','put'].includes(d.option_type) || !Number.isFinite(d.strike) || !(d.strike>0)
      || !Number.isFinite(d.contract_size) || !(d.contract_size>0) || !d.quote_currency || !d.settlement_currency) throw Error('INVALID_OPTION_METADATA');
  return { instrument_id:d.instrument_name, underlying:d.base_currency, option_type:d.option_type, strike:String(d.strike),
    expiry_time_ms:timestamp(d.expiration_timestamp), creation_time_ms:timestamp(d.creation_timestamp),
    contract_size:String(d.contract_size), price_currency:d.quote_currency, settlement_currency:d.settlement_currency,
    amount_unit:d.base_currency, tick_size:String(d.tick_size), min_trade_amount:String(d.min_trade_amount) };
}

export function normalizeQuote(message, metadata) {
  const d=message.params?.data;
  if (!d || message.params.channel !== `quote.${metadata.instrument_id}` || d.instrument_name !== metadata.instrument_id) throw Error('WRONG_QUOTE_CHANNEL');
  const row={product:'OPTION_BBO', venue:'deribit', market:'option', ...metadata,
    exchange_time_ms:timestamp(d.timestamp), source_channel:message.params.channel,
    bid_price:numberOrNull(d.best_bid_price), bid_amount:numberOrNull(d.best_bid_amount),
    ask_price:numberOrNull(d.best_ask_price), ask_amount:numberOrNull(d.best_ask_amount)};
  row.quality_flags=[];
  for (const side of ['bid','ask']) if (!(Number(row[side+'_price'])>0 && Number(row[side+'_amount'])>0)) row.quality_flags.push(`NO_${side.toUpperCase()}`);
  if (Number(row.bid_price)>0 && Number(row.ask_price)>0 && Number(row.bid_price)>=Number(row.ask_price)) row.quality_flags.push(Number(row.bid_price)===Number(row.ask_price)?'LOCKED':'CROSSED');
  row.sequence_continuity_proven=false; // quote channel has no exchange sequence.
  return row;
}

export function quoteShards(metadata, size=200) {
  const names=[...metadata.keys()].sort();
  return Array.from({length:Math.ceil(names.length/size)},(_,i)=>names.slice(i*size,(i+1)*size));
}
