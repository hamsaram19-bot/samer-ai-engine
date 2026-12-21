const EPSILON = 1e-12;
function finite(v, n) {
  if (typeof v !== "number" || !Number.isFinite(v)) throw new TypeError(`${n} must be a finite number`);
  return v;
}
function validate(p) {
  if (!p || typeof p !== "object") throw new TypeError("params must be an object");
  if (!["LONG", "SHORT"].includes(p.side)) throw new TypeError("side must be LONG or SHORT");
  for (const k of ["entryPrice","tpPrice","slPrice","qty","makerFeeRate","takerFeeRate","fundingRate","slippageRate","minNetProfitUsdt"]) finite(p[k], k);
  for (const k of ["entryPrice","tpPrice","slPrice","qty"]) if (p[k] <= 0) throw new RangeError(`${k} must be greater than zero`);
  for (const k of ["makerFeeRate","takerFeeRate","slippageRate"]) if (p[k] < 0 || p[k] >= 1) throw new RangeError(`${k} must be in [0, 1)`);
  if (p.minNetProfitUsdt < 0) throw new RangeError("minNetProfitUsdt cannot be negative");
  if (typeof p.entryIsMaker !== "boolean" || typeof p.exitIsMaker !== "boolean") throw new TypeError("entryIsMaker and exitIsMaker must be booleans");
  const periods = p.fundingPeriods ?? 1;
  if (!Number.isInteger(periods) || periods < 0) throw new RangeError("fundingPeriods must be a non-negative integer");
  return periods;
}
const dir = side => side === "LONG" ? 1 : -1;
const fee = (maker, p) => maker ? p.makerFeeRate : p.takerFeeRate;
function core(p, periods) {
  const d = dir(p.side), entryFeeRate = fee(p.entryIsMaker,p), exitFeeRate = fee(p.exitIsMaker,p);
  const effectiveEntryPrice = p.entryPrice * (1 + d*p.slippageRate);
  const effectiveTpPrice = p.tpPrice * (1 - d*p.slippageRate);
  const effectiveSlPrice = p.slPrice * (1 - d*p.slippageRate);
  const entryNotional = effectiveEntryPrice*p.qty;
  const entryFeeUsdt = entryNotional*entryFeeRate;
  const tpExitFeeUsdt = effectiveTpPrice*p.qty*exitFeeRate;
  const slExitFeeUsdt = effectiveSlPrice*p.qty*exitFeeRate;
  // Positive funding: LONG pays, SHORT receives; negative funding reverses it.
  const fundingCostUsdt = entryNotional*p.fundingRate*periods*d;
  const grossTpPnlUsdt = (effectiveTpPrice-effectiveEntryPrice)*p.qty*d;
  const grossSlPnlUsdt = (effectiveSlPrice-effectiveEntryPrice)*p.qty*d;
  const netTpProfitUsdt = grossTpPnlUsdt-entryFeeUsdt-tpExitFeeUsdt-fundingCostUsdt;
  const netSlPnlUsdt = grossSlPnlUsdt-entryFeeUsdt-slExitFeeUsdt-fundingCostUsdt;
  const denominator = d-exitFeeRate;
  let breakEvenPrice = null, breakEvenError = null;
  if (Math.abs(denominator)<EPSILON) breakEvenError = "INVALID_BREAK_EVEN_DENOMINATOR";
  else {
    const effectiveExit = (d*effectiveEntryPrice+(entryFeeUsdt+fundingCostUsdt)/p.qty)/denominator;
    breakEvenPrice = effectiveExit/(1-d*p.slippageRate);
    if (!Number.isFinite(breakEvenPrice)||breakEvenPrice<=0) { breakEvenPrice=null; breakEvenError="INVALID_BREAK_EVEN_PRICE"; }
  }
  return {entryFeeRate,exitFeeRate,effectiveEntryPrice,effectiveTpPrice,effectiveSlPrice,entryNotional,entryFeeUsdt,tpExitFeeUsdt,slExitFeeUsdt,fundingCostUsdt,grossTpPnlUsdt,grossSlPnlUsdt,netTpProfitUsdt,netSlPnlUsdt,breakEvenPrice,breakEvenError};
}
export function futuresPreTradeGuard(p) {
  const periods=validate(p), d=dir(p.side), m=core(p,periods);
  const validDirection=d*(p.tpPrice-p.entryPrice)>0 && d*(p.slPrice-p.entryPrice)<0;
  const checks={validDirection,positiveNetProfit:m.netTpProfitUsdt>0,minimumNetProfit:m.netTpProfitUsdt>p.minNetProfitUsdt,validBreakEven:m.breakEvenPrice!==null};
  const reasons=[];
  if(!validDirection) reasons.push("TP_SL_DIRECTION_INVALID");
  if(m.netTpProfitUsdt<=0) reasons.push("TP_NET_PROFIT_NOT_POSITIVE");
  if(m.netTpProfitUsdt<=p.minNetProfitUsdt) reasons.push("TP_NET_PROFIT_NOT_ABOVE_MINIMUM");
  if(m.breakEvenPrice===null) reasons.push(m.breakEvenError);
  return {allowed:Object.values(checks).every(Boolean),side:p.side,reasons,checks,metrics:{...m,entryPrice:p.entryPrice,tpPrice:p.tpPrice,slPrice:p.slPrice,qty:p.qty,fundingRate:p.fundingRate,fundingPeriods:periods,slippageRate:p.slippageRate,minNetProfitUsdt:p.minNetProfitUsdt,profitAboveMinimumUsdt:m.netTpProfitUsdt-p.minNetProfitUsdt},assumptions:{contractType:"linear USDT-M",positiveFunding:"LONG pays; SHORT receives",fundingPeriods:periods,slippageAppliedAdverselyOnEntryAndExit:true}};
}
export function calculateBreakEvenStopPrice(p) {
  const periods=validate({...p,tpPrice:p.tpPrice??p.entryPrice,slPrice:p.slPrice??p.entryPrice,minNetProfitUsdt:p.minNetProfitUsdt??0});
  const activation=finite(p.activationProfitUsdt,"activationProfitUsdt");
  if(activation<0) throw new RangeError("activationProfitUsdt cannot be negative");
  const d=dir(p.side), entryRate=fee(p.entryIsMaker,p), exitRate=fee(p.exitIsMaker,p);
  const effectiveEntry=p.entryPrice*(1+d*p.slippageRate), entryFee=effectiveEntry*p.qty*entryRate;
  const funding=effectiveEntry*p.qty*p.fundingRate*periods*d, denominator=d-exitRate;
  if(Math.abs(denominator)<EPSILON) throw new Error("INVALID_BREAK_EVEN_DENOMINATOR");
  const exitFor=profit=>(d*effectiveEntry+(entryFee+funding+profit)/p.qty)/denominator;
  const convert=x=>x/(1-d*p.slippageRate);
  const breakEvenStopPrice=convert(exitFor(0)), activationPrice=convert(exitFor(activation));
  if(![breakEvenStopPrice,activationPrice].every(x=>Number.isFinite(x)&&x>0)) throw new Error("INVALID_CALCULATED_PRICE");
  return {side:p.side,activationProfitUsdt:activation,activationPrice,breakEvenStopPrice,entryFeeUsdt:entryFee,fundingCostUsdt:funding,exitFeeRate:exitRate,slippageRate:p.slippageRate,fundingPeriods:periods};
}
