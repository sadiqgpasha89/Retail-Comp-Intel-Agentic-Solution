/**
 * Browser check: hostile source text must render as text on every dashboard view.
 *
 * 1. AUTH_MODE=demo make run
 * 2. Open http://localhost:8000, wait for the page to load, paste this whole file into the developer console.
 * 3. The last line must be "XSS check PASSED". Reload the page afterwards (it replaces the on-screen data).
 *
 * It feeds hostile strings to the real render functions through a stubbed fetch, so nothing is sent to the
 * server. It then clicks the generated buttons and confirms they receive the exact hostile IDs.
 */
(async () => {
  const hostile = name => `${name}'"); window.__xss = 1; ('<img src=x onerror="window.__xss=1"><b data-xss>&amp;</b>`;
  const failures = [];
  const check = (ok, what) => { if (!ok) failures.push(what); };
  const real = {
    fetch: window.fetch, alert: window.alert, EventSource: window.EventSource,
    analyzeSingleSku, startStreamingAnalysis, approveRecommendation, resolveHitl, searchNodeById
  };
  delete window.__xss;

  const reply = body => async () => ({ ok: true, json: async () => body });
  const calls = [];
  const spy = name => (...args) => calls.push([name, ...args]);

  // Checks one container: no injected markup, no inline handlers, hostile text visible as text.
  const inspect = (id, expected) => {
    const el = document.getElementById(id);
    check(el, `${id}: missing`);
    if (!el) return;
    check(!el.querySelector('img, [data-xss]'), `${id}: markup was injected`);
    check(![...el.querySelectorAll('*')].some(n => [...n.attributes].some(a => a.name.startsWith('on'))), `${id}: inline handler`);
    expected.forEach(name => check(el.textContent.includes(hostile(name)), `${id}: "${name}" not shown as text`));
  };
  const clickAll = selector => document.querySelectorAll(selector).forEach(b => b.click());
  const received = (fn, ...args) =>
    check(calls.some(c => JSON.stringify(c) === JSON.stringify([fn, ...args])), `${fn}: button did not pass ${args[0]}`);

  try {
    window.alert = () => {};
    analyzeSingleSku = spy('analyze');
    startStreamingAnalysis = spy('stream');
    approveRecommendation = spy('approve');
    resolveHitl = spy('resolve');
    searchNodeById = spy('focus');

    // Recommendations
    const rec = {
      urgency: hostile('urgency'), action_type: hostile('action'), internal_sku: hostile('isku'),
      competitor_sku: hostile('csku'), category_price_index: 1, internal_title: hostile('title'),
      executive_directive: hostile('directive'), internal_price: 1, competitor_name: hostile('merchant'),
      competitor_price: 1, price_gap_pct: hostile('gap'), recommended_price: 2, projected_margin_pct: hostile('margin'),
      strategic_rationale: hostile('rationale'), action_steps: [hostile('step')], guardrails: hostile('guardrail'),
      workflow_id: hostile('workflow')
    };
    const estimated = { ...rec, estimate: { currency: hostile('ecurrency'), margin_delta_expected: 1, margin_delta_low: 0,
      margin_delta_high: 2, assumptions: [hostile('assumption')],
      provenance: { source: hostile('esource'), period: hostile('period'), recorded_by: hostile('recorder') } } };
    const gapped = { ...rec, estimate_gap: { message: hostile('gapmessage'), missing: [hostile('missing')] } };
    renderRecommendations({ top_actions: [estimated, gapped] });
    inspect('recommendations-container', ['ecurrency', 'assumption', 'esource', 'period', 'recorder', 'gapmessage', 'missing']);
    renderRecommendations({ top_actions: [rec] });
    inspect('recommendations-container', ['urgency', 'isku', 'csku', 'title', 'directive', 'merchant', 'gap', 'margin', 'rationale', 'step', 'guardrail']);
    clickAll('#recommendations-container button');
    received('stream', rec.competitor_sku);
    received('approve', rec.workflow_id, rec.action_type, rec.internal_sku, 2);

    // Market feed, tier chips, comparison view
    const item = {
      competitor_name: hostile('merchant'), competitor_tier: hostile('tier'), competitor_sku: hostile('csku'),
      title: hostile('title'), brand: hostile('brand'), raw_category: hostile('category'), scraped_base_price: 2,
      effective_price: 1, stock_status: hostile('stock'), fulfillment_latency_days: 2,
      price: { currency: hostile('currency'), source_currency: hostile('currency'), gap: hostile('pricegap') },
      specifications: { oem_factory_id: hostile('oem') }, on_page_coupon: 0, gtin: '1'
    };
    competitorCatalog = [item];
    internalCatalog = [{ sku: hostile('isku'), brand: hostile('ibrand'), canonical_category: hostile('icategory'),
      specifications: { oem_factory_id: hostile('ioem') } }];
    // Comparing a listing also loads its history.
    window.fetch = reply({
      price_history: [{ observed_at: hostile('seen'), quote: { effective_price: 1, currency: hostile('hcurrency') } }],
      availability_history: [{ observed_at: hostile('aseen'), availability: { state: hostile('hstate') } }],
      price_changes: [{ direction: hostile('direction'), pct_change: hostile('pct') }],
      availability_changes: [{ detail: hostile('detail') }],
      hypotheses: [{ label: hostile('hlabel'), confidence: 0.5, caveat: hostile('caveat') }]
    });
    renderCompetitorTable([item]);
    // The table shows only the last '>' segment of the category, so its full text is checked in the comparison view.
    inspect('competitor-table-body', ['merchant', 'tier', 'csku', 'title', 'stock', 'currency']);
    calls.length = 0;
    clickAll('#competitor-table-body button');
    received('analyze', item.competitor_sku);
    received('stream', item.competitor_sku);

    renderTierBoxes([item]);
    inspect('tier1-cases', ['csku']);

    renderComparisonView({
      competitor_sku: item.competitor_sku, target_internal_sku: hostile('isku'), target_internal_title: hostile('ititle'),
      resolution_tier: hostile('restier'), verdict: hostile('verdict'), reasoning: hostile('reasoning'),
      confidence: 0.5, competitor_effective_price: 1, internal_price: 1, availability: { state: hostile('state') },
      price_breakdown: { currency: hostile('qcurrency'), source_currency: hostile('qsource'), gap: hostile('qgap'),
        flags: [hostile('flag')], breakdown: { lines: [{ label: hostile('line'), applied: true, amount: 1 },
          { label: 'x', applied: false, reason: hostile('why') }] },
        fx: { from_currency: hostile('from'), to_currency: hostile('to'), rate: 1, source: hostile('fxsource'), as_of: hostile('asof') } }
    });
    await new Promise(resolve => setTimeout(resolve, 100));
    inspect('listing-signals', ['seen', 'hcurrency', 'aseen', 'hstate', 'direction', 'pct', 'detail', 'hlabel', 'caveat']);
    inspect('comparison-view', ['merchant', 'csku', 'title', 'brand', 'category', 'oem', 'isku', 'ititle',
      'ibrand', 'icategory', 'ioem', 'restier', 'verdict', 'reasoning', 'state', 'qcurrency', 'qsource', 'qgap', 'flag',
      'line', 'why', 'from', 'to', 'fxsource', 'asof']);
    calls.length = 0;
    clickAll('#comparison-view button');
    received('stream', item.competitor_sku);

    // Failed analysis: the server's reason is shown, as text
    window.fetch = async () => ({ ok: false, status: 422, json: async () => ({ detail: hostile('analysisdetail') }) });
    await real.analyzeSingleSku(hostile('failedsku'));
    inspect('comparison-view', ['failedsku', 'analysisdetail']);

    // Agent stream
    window.EventSource = function () { this.close = () => {}; };
    real.startStreamingAnalysis(hostile('csku'));
    inspect('streaming-console', ['csku']);
    appendStreamMessage({ phase: hostile('phase').toUpperCase(), agent: hostile('agent'), action: hostile('stepaction'),
      duration_ms: hostile('duration'), details: { sub_tasks: [hostile('subtask')] } });
    appendStreamMessage({ details: { match_type: hostile('matchtype') } });
    appendStreamMessage({ details: { causal_intent: hostile('intent'), recommended_action: hostile('recaction') } });
    appendStreamMessage({ details: { other: '<img src=x onerror="window.__xss=1">' } });
    renderStreamCompletion({ competitor_sku: hostile('donesku'), target_internal_sku: hostile('doneisku'),
      verdict: hostile('doneverdict'), total_steps_executed: hostile('stepcount'),
      strategy: { causal_intent: hostile('doneintent'), recommended_action: hostile('doneaction'),
        price_gap_per_unit_usd: 1, strategic_briefing: hostile('briefing') } });
    appendStreamError({ message: hostile('error') });
    inspect('streaming-console', ['agent', 'stepaction', 'duration', 'subtask', 'matchtype', 'intent', 'recaction',
      'donesku', 'doneisku', 'doneverdict', 'stepcount', 'doneintent', 'doneaction', 'briefing', 'error']);

    // Knowledge graph side pane
    const node = { id: hostile('node'), type: hostile('type'), properties: { title: hostile('nodetitle') } };
    kgData = { nodes: [node], links: [{ source: node.id, target: hostile('other'), relationship: hostile('relation') }] };
    selectKgNode(node);
    inspect('kg-node-details', ['node', 'type', 'nodetitle', 'other', 'relation']);
    calls.length = 0;
    clickAll('#kg-node-details button');
    received('focus', hostile('other'));

    // Review queue
    window.fetch = reply([{ task_id: hostile('task'), competitor_sku: hostile('csku'), internal_sku_candidate: hostile('isku'),
      escalation_reason: hostile('reason'), status: hostile('status') }]);
    await fetchHitlQueue();
    inspect('hitl-table-body', ['task', 'csku', 'isku', 'reason', 'status']);
    calls.length = 0;
    clickAll('#hitl-table-body button');
    received('resolve', hostile('task'), 'APPROVE');
    received('resolve', hostile('task'), 'REJECT');

    // Benchmark, chaos banner, pipeline summary
    window.fetch = reply({ accuracy: 1, passed_count: hostile('passed'), total_benchmarks: hostile('total'),
      detailed_results: [{ benchmark_id: hostile('bench'), competitor_sku: hostile('csku'), challenge_class: hostile('class'),
        expected: hostile('expected'), actual: hostile('actual') }] });
    document.getElementById('benchmark-summary-card')?.remove();
    await runGoldenEval();
    inspect('benchmark-table-body', ['bench', 'csku', 'class', 'expected', 'actual']);
    inspect('benchmark-summary-card', ['passed', 'total']);
    window.fetch = async () => { throw new Error(hostile('evalerror')); };
    await runGoldenEval();
    inspect('benchmark-table-body', ['evalerror']);

    window.fetch = reply({ active_attacks: [{ type: hostile('attack') }], quarantined_payloads: hostile('quarantine'),
      isolated_phantoms: hostile('phantom'), auto_reconciled_count: hostile('healed') });
    await fetchChaosStatus();
    inspect('chaos-status-banner', ['attack', 'quarantine', 'phantom', 'healed']);

    // The pipeline run also refreshes other views; fail those requests quietly.
    window.fetch = async url => {
      if (!String(url).includes('run-full-lifecycle')) throw new Error('stubbed');
      return { ok: true, json: async () => ({ duration_ms: hostile('ms'), total_datapoints_processed: hostile('points'),
        active_recommendations_count: hostile('count'), price_actions_with_estimate: hostile('estimates') }) };
    };
    await triggerFullPipelineWorkflow();
    inspect('pipeline-modal-summary', ['ms', 'points', 'count', 'estimates']);
    window.fetch = async () => { throw new Error(hostile('pipelineerror')); };
    await triggerFullPipelineWorkflow();
    inspect('pipeline-modal-summary', ['pipelineerror']);
    closePipelineModal();

    await new Promise(resolve => setTimeout(resolve, 1500));   // let any injected handler or stage timer run
    check(window.__xss === undefined, 'injected script ran');
  } catch (err) {
    failures.push(`check crashed: ${err.stack || err}`);
  } finally {
    window.fetch = real.fetch;
    window.alert = real.alert;
    window.EventSource = real.EventSource;
    ({ analyzeSingleSku, startStreamingAnalysis, approveRecommendation, resolveHitl, searchNodeById } = real);
  }
  const result = failures.length ? `XSS check FAILED:\n${failures.join('\n')}` : 'XSS check PASSED';
  console.log(result);
  return result;
})();
