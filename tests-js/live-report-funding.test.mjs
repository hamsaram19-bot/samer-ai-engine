import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';

const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8');
const source = html.match(/function renderReportFunding\(data\)\{[\s\S]*?\n\}/)[0];

function render(data) {
  const elements = {};
  const document = { getElementById: id => {
    assert.ok(html.includes('id="' + id + '"'), 'missing element ' + id);
    return (elements[id] ||= { textContent: '' });
  } };
  runInNewContext(source + ';renderReportFunding(data);', { document, data, fmt: String, Date, Number });
  return id => elements[id].textContent;
}

test('incomplete funding shows observed amounts, unknown totals and Persian warnings', () => {
  const text = render({
    funding_fetch_complete: false, funding_covers_full_lifecycle: false,
    funding_fetch_errors: ['funding_history_exceeds_90_days'],
    funding_observed_partial_net_cashflow_usdt: '-0.03', funding_net_cashflow_usdt: null,
    fee_data_complete: false, fee_missing_rows: 2, gross_pnl_complete: false,
    persistence_complete: false,
  });
  assert.equal(text('reportFundingObservedNet'), '-0.03');
  assert.equal(text('reportFundingNet'), 'نامشخص');
  for (const phrase of ['ناقص است', '۹۰ روز', 'جزئی', 'منتسب‌نشده', 'ذخیره‌سازی']) {
    assert.ok(text('reportFundingWarnings').includes(phrase), phrase);
  }
  assert.ok(text('reportDataCompleteness').includes('ناقص'));
});

test('complete funding still states that it is unattributed', () => {
  const text = render({
    funding_fetch_complete: true, funding_covers_full_lifecycle: true,
    funding_net_cashflow_usdt: '0.5', fee_data_complete: true, gross_pnl_complete: true,
    persistence_complete: true,
  });
  assert.equal(text('reportFundingNet'), '0.5');
  assert.ok(!text('reportFundingWarnings').includes('دریافت فاندینگ ناقص'));
  assert.ok(text('reportFundingWarnings').includes('منتسب‌نشده'));
});
