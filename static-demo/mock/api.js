/* F4 静态演示版 · Mock API
 * ---------------------------------------------------------------
 * 用浏览器内数据模拟 F4 代码版的服务端接口，接口路径、返回结构、
 * 状态码、角色裁剪规则与 server.py 保持一致，前端无需改动一行。
 *
 * 与代码版的差别（必须清楚）：
 * - 权限、限流、审计日志都在浏览器里"演"出来，改前端就能绕过，不构成安全证据；
 * - 数据存在 localStorage，清缓存即还原；点右下角"重置数据"可回到初始快照；
 * - AI 建议由本地规则生成（等同代码版的 mock/规则引擎），不调用真实模型。
 */
(function () {
  'use strict';

  var KEY = 'f4static_db_v1';
  var SKEY = 'f4static_session_v1';
  var MEM = {};

  function store(k, v) {
    try {
      if (v === undefined) return localStorage.getItem(k);
      if (v === null) return localStorage.removeItem(k);
      localStorage.setItem(k, v);
    } catch (e) { /* file:// 或隐私模式下退化为内存 */ }
    return v === undefined ? MEM[k] : (MEM[k] = v);
  }

  function clone(o) { return JSON.parse(JSON.stringify(o)); }

  var DB = (function () {
    var raw = store(KEY);
    if (raw) { try { return JSON.parse(raw); } catch (e) {} }
    return clone(window.MOCK_DB);
  })();

  function save() { store(KEY, JSON.stringify(DB)); }

  window.F4_RESET = function () {
    DB = clone(window.MOCK_DB);
    store(KEY, null);
    store(SKEY, null);
    location.reload();
  };

  /* ---------------- 基础工具 ---------------- */
  var STAGES = ['简历待处理', '简历筛选', '技术初筛', '面试安排', '人工评估', '已录用'];
  var TERMINAL = ['已录用', '已淘汰'];
  var SLA = { '简历待处理': 1, '简历筛选': 3, '技术初筛': 3, '面试安排': 2, '人工评估': 5 };
  var ROLE_PERMS = {
    HR: ['view_all', 'create_app', 'advance', 'reject', 'run_ai', 'review'],
    INTERVIEWER: ['view_assigned', 'view_ai', 'evaluate'],
    ADMIN: ['admin_ops', 'view_logs', 'view_metrics']
  };
  var THRESHOLDS = { successRateMin: 80, successRateCritical: 60, avgLatencyMaxMs: 45000, deniedOpsMax: 5, pendingReviewMax: 3 };
  var MAX_NOTE = 200, MAX_CODE = 20, MAX_REASON = 500, MAX_COMMENT = 500;

  function pad(n) { return String(n).padStart(2, '0'); }
  function now() { return Date.now(); }
  function tsText(ms) {
    var d = new Date(ms);
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' +
      pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
  }
  function newId(p) {
    var d = new Date();
    return p + d.getFullYear() + pad(d.getMonth() + 1) + pad(d.getDate()) + pad(d.getHours()) +
      pad(d.getMinutes()) + pad(d.getSeconds()) + String(Math.floor(Math.random() * 10000)).padStart(4, '0');
  }
  function maskPhone(p) {
    var s = String(p || '');
    return s.length >= 7 ? s.slice(0, 3) + '****' + s.slice(-4) : s;
  }
  function maskEmail(e) {
    var s = String(e || ''), at = s.indexOf('@');
    if (at < 1) return s;
    var head = s.slice(0, at), tail = s.slice(at);
    return head.slice(0, Math.min(3, head.length)) + '*'.repeat(Math.max(1, head.length - 3)) + tail;
  }
  function maskText(t) {
    return String(t || '')
      .replace(/(?<!\d)(\d{6})\d{8}(\d{3}[\dXx])(?!\d)/g, function (_, a, b) { return a + '********' + b; })
      .replace(/(?<!\d)1[3-9]\d{9}(?!\d)/g, function (m) { return m.slice(0, 3) + '****' + m.slice(-4); })
      .replace(/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/g, function (m) { return maskEmail(m); });
  }
  function maskName(n) {
    var s = String(n || '');
    return s ? s.slice(0, 1) + '*'.repeat(Math.max(1, s.length - 1)) : s;
  }
  function workdaysBetween(a, b) {
    if (!a || !b || b <= a) return 0;
    var d = Math.floor(a / 86400000), end = Math.floor(b / 86400000), n = 0;
    for (var t = d + 1; t <= end; t++) {
      var wd = new Date(t * 86400000).getDay();
      if (wd !== 0 && wd !== 6) n++;
    }
    return n;
  }
  function hasPerm(u, p) { return !!u && (ROLE_PERMS[u.role] || []).indexOf(p) >= 0; }
  function canView(u, app) {
    if (!u) return false;
    if (u.role === 'HR') return true;
    if (u.role === 'INTERVIEWER') return app.interviewer_id === u.id;
    return false;
  }
  function byId(arr, key, val) { for (var i = 0; i < arr.length; i++) if (arr[i][key] === val) return arr[i]; return null; }

  /* ---------------- 视图裁剪 ---------------- */
  function viewApp(u, app) {
    var full = u.role === 'HR';
    return {
      id: app.id,
      candidateName: full ? app.candidate_name : maskName(app.candidate_name),
      phone: full ? app.phone : maskPhone(app.phone),
      email: full ? app.email : maskEmail(app.email),
      idCard: full ? (app.id_card || '') : maskIdStr(app.id_card || ''),
      resumeSummary: full ? app.resume_summary : maskResume(app.resume_summary, app.candidate_name),
      jobId: app.job_id,
      currentStage: app.current_stage,
      owner: app.owner,
      interviewerId: app.interviewer_id,
      evalResult: app.eval_result,
      notes: full ? app.notes : '',
      rejectReason: full ? app.reject_reason : maskText(app.reject_reason),
      createdAt: app.created_at,
      updatedAt: app.updated_at,
      stayWorkdays: workdaysBetween(app.updated_at, now()),
      slaWorkdays: SLA[app.current_stage]
    };
  }
  function maskIdStr(v) {
    var s = String(v || '');
    return s.length >= 10 ? s.slice(0, 6) + '********' + s.slice(-4) : s;
  }
  function validIdCard(v) {
    var s = String(v || '').toUpperCase();
    if (!/^\d{17}[\dX]$/.test(s)) return false;
    var w = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2], t = 0;
    for (var i = 0; i < 17; i++) t += parseInt(s[i], 10) * w[i];
    return '10X98765432'[t % 11] === s[17];
  }
  function maskResume(text, name) {
    var s = String(text || '');
    if (name) s = s.split(name).join(maskName(name));
    return maskText(s);
  }
  function aiRunView(u, r) {
    var d = clone(r);
    if (u.role !== 'HR') delete d.input_masked;
    return d;
  }
  function permsFor(u, app) {
    var terminal = TERMINAL.indexOf(app.current_stage) >= 0;
    return {
      canAdvance: hasPerm(u, 'advance') && !terminal,
      canReject: hasPerm(u, 'reject') && !terminal,
      canRunAi: hasPerm(u, 'run_ai') && !terminal,
      canReview: hasPerm(u, 'review'),
      canEvaluate: hasPerm(u, 'evaluate') && canView(u, app) && TERMINAL.indexOf(app.current_stage) < 0,
      canViewMaterial: u.role === 'HR'
    };
  }

  /* ---------------- 审计日志 ---------------- */
  function logOp(u, targetType, targetId, action, before, after, result, reason) {
    DB.op_logs.push({
      log_id: newId('LOG'),
      operator_id: u ? u.id : 'anonymous',
      operator_role: u ? u.role : 'NONE',
      target_type: targetType,
      target_id: targetId,
      action: action,
      before_value: before == null ? '' : maskText(JSON.stringify(before)),
      after_value: after == null ? '' : maskText(JSON.stringify(after)),
      result: result,
      reason: maskText(reason || ''),
      request_id: 'REQ' + String(now()).slice(-8),
      created_at: now()
    });
  }

  /* ---------------- 会话 ---------------- */
  function currentUser() {
    var id = store(SKEY);
    if (!id) return null;
    var u = byId(DB.users, 'id', id);
    return u ? { id: u.id, name: u.name, role: u.role, title: u.title } : null;
  }

  // AI 结果与人工修改的差异摘要（与代码版 diff_text 同口径：改了哪几段、增删多少字）
  function diffText(a, b) {
    a = String(a || '').trim(); b = String(b || '').trim();
    if (!b || a === b) return { changed: false, ratio: 1, added: 0, removed: 0, snippet: '' };
    var n = Math.min(a.length, b.length), same = 0;
    for (var i = 0; i < n; i++) if (a[i] === b[i]) same++;
    var added = Math.max(0, b.length - same), removed = Math.max(0, a.length - same);
    var ratio = Math.round((1 - (added + removed) / Math.max(a.length, b.length, 1)) * 1000) / 1000;
    return { changed: true, ratio: ratio, added: added, removed: removed, snippet: b.slice(0, 80) };
  }

  /* ---------------- 规则引擎（等同代码版 mock） ---------------- */
  function ruleEngine(app) {
    var r = (app.resume_summary || '').trim();
    var idx = STAGES.indexOf(app.current_stage);
    var next = STAGES[idx + 1] || null;
    var missing = [];
    ['接口测试', '自动化', '性能测试', '脚本', 'SQL'].forEach(function (k) {
      if (r.indexOf(k) < 0) missing.push(k);
    });
    if (!r) {
      return {
        recommendation: '人工复核（简历信息不足）',
        reason: '简历摘要为空，无法判断能力与岗位匹配度，建议先补齐材料再评估。',
        needHumanReview: true, targetStage: null,
        evidence: [], risks: ['缺少简历信息，AI 无法给出可追溯依据'],
        missingInformation: ['简历摘要', '项目经历'], nextStep: '人工联系候选人补充简历', confidence: 0.35
      };
    }
    if (missing.length >= 3) {
      return {
        recommendation: '人工复核（能力证据不足）',
        reason: '简历未体现' + missing.slice(0, 3).join('、') + '等关键能力，建议人工确认后再推进。',
        needHumanReview: true, targetStage: null,
        evidence: ['简历摘要 ' + r.length + ' 字', '当前阶段：' + app.current_stage],
        risks: ['关键能力缺少证据', '直接推进可能放大面试成本'],
        missingInformation: missing, nextStep: '安排一次 15 分钟电话初筛', confidence: 0.62
      };
    }
    return {
      recommendation: next ? '推进到「' + next + '」' : '可进入录用审批',
      reason: '简历已覆盖 ' + (5 - missing.length) + '/5 项关键能力' + (missing.length ? '，仍缺少' + missing.join('、') : '') + '，与岗位要求基本匹配。',
      needHumanReview: app.current_stage === '人工评估', targetStage: next,
      evidence: ['简历摘要 ' + r.length + ' 字', '命中能力：接口测试/自动化/性能测试/脚本/SQL 中 ' + (5 - missing.length) + ' 项'],
      risks: missing.length ? ['仍缺少：' + missing.join('、')] : [],
      missingInformation: missing, nextStep: next ? '由招聘专员确认后推进到「' + next + '」' : '提交用人部门审批', confidence: 0.78
    };
  }

  function runAi(user, app) {
    var fault = DB.settings.fault_mode || 'none';
    var started = now();
    var status = 'SUCCESS', source = 'mock', errType = '', errMsg = '', out;
    if (fault !== 'none') {
      status = 'FALLBACK'; source = 'fault_injected';
      errType = { fail: 'AI_HTTP_502', timeout: 'AI_TIMEOUT', badjson: 'AI_BAD_JSON', missing: 'AI_MISSING_FIELD' }[fault] || 'AI_ERROR';
      errMsg = { fail: '接口失败 502（故障注入）', timeout: '响应超时（故障注入）', badjson: '返回非 JSON（故障注入）', missing: '字段缺失（故障注入）' }[fault] || '故障注入';
      out = {
        recommendation: '人工复核（降级建议）',
        reason: 'AI 服务不可用，已降级为本地规则：请人工评估简历与岗位匹配度。',
        needHumanReview: true, targetStage: null,
        evidence: ['降级触发：' + errType], risks: ['AI 结果不可用，建议人工复核'],
        missingInformation: [], nextStep: '人工推进或稍后重试', confidence: 0.4
      };
    } else {
      out = ruleEngine(app);
    }
    var issue = status === 'FAILED' ? (errType || 'AI_CALL_FAILED')
      : (status === 'FALLBACK' ? (errType || 'FAULT_' + String(fault).toUpperCase()) : 'NONE');
    var rec = {
      output_type: fault !== 'none' ? 'fallback_rules' : (status === 'SUCCESS' ? 'mock_rules' : 'failed'),
      issue_type: issue,
      fault_mode: fault,
      ai_run_id: newId('AIR'),
      target_id: app.id,
      task_name: '候选人推进建议（N1-N7）',
      prompt_version: 'f4-v1.3',
      model_name: status === 'SUCCESS' ? 'mock-rules' : 'fault-injected',
      source: source,
      input_summary: app.id + ' · ' + app.current_stage + ' · 停留 ' + workdaysBetween(app.updated_at, now()) + ' 工作日 · 简历 ' + (app.resume_summary || '').length + ' 字',
      input_masked: JSON.stringify({ target: app.id, stage: app.current_stage, resumeSummary: maskText(app.resume_summary || '') }),
      output_result: JSON.stringify(out),
      run_status: status,
      error_type: errType,
      error_message: errMsg,
      latency_ms: Math.round(220 + Math.random() * 680),
      need_human_review: out.needHumanReview ? 1 : 0,
      created_at: started
    };
    DB.ai_runs.push(rec);
    return rec;
  }

  /* ---------------- 指标 ---------------- */
  function metrics() {
    var runs = DB.ai_runs;
    var total = runs.length;
    var success = runs.filter(function (r) { return r.run_status === 'SUCCESS'; }).length;
    var fallback = runs.filter(function (r) { return r.run_status === 'FALLBACK'; }).length;
    var failed = runs.filter(function (r) { return r.run_status === 'FAILED'; }).length;
    var avgAll = total ? runs.reduce(function (s, r) { return s + (r.latency_ms || 0); }, 0) / total : 0;
    var okRuns = runs.filter(function (r) { return r.run_status === 'SUCCESS'; });
    var avgOk = okRuns.length ? okRuns.reduce(function (s, r) { return s + (r.latency_ms || 0); }, 0) / okRuns.length : 0;
    var reviews = DB.ai_reviews.length;
    var adopted = DB.ai_reviews.filter(function (v) { return v.decision === 'ADOPT'; }).length;
    var denied = DB.op_logs.filter(function (l) { return l.result === 'DENIED'; }).length;
    var dayAgo = now() - 86400000;
    var denied24 = DB.op_logs.filter(function (l) { return l.result === 'DENIED' && l.created_at >= dayAgo; }).length;
    var reviewed = {};
    DB.ai_reviews.forEach(function (v) { reviewed[v.ai_run_id] = 1; });
    var pending = runs.filter(function (r) { return r.run_status === 'SUCCESS' && !reviewed[r.ai_run_id]; }).length;

    var ai = {
      total: total, success: success, fallback: fallback, failed: failed,
      successRate: total ? Math.round(success / total * 1000) / 10 : 0,
      avgLatencyAllMs: Math.round(avgAll * 10) / 10,
      avgLatencySuccessMs: Math.round(avgOk * 10) / 10
    };
    var review = { total: reviews, adopted: adopted, pending: pending, adoptRate: reviews ? Math.round(adopted / reviews * 1000) / 10 : 0 };
    var security = { deniedOps: denied, deniedOps24h: denied24, totalOps: DB.op_logs.length, applications: DB.applications.length };

    function alert(level, metric, current, rule, suggestion) {
      return { level: level, triggered: level !== 'ok', metric: metric, current: current, rule: rule, suggestion: suggestion };
    }
    var alerts = [];
    if (total === 0) alerts.push(alert('ok', 'AI 调用成功率', '无数据', '≥ ' + THRESHOLDS.successRateMin + '%', '尚无运行记录。'));
    else if (ai.successRate < THRESHOLDS.successRateCritical) alerts.push(alert('critical', 'AI 调用成功率', ai.successRate + '%', '< ' + THRESHOLDS.successRateCritical + '%（严重）', '成功率跌破严重线：检查模型接入与密钥，确认人工通道可用。'));
    else if (ai.successRate < THRESHOLDS.successRateMin) alerts.push(alert('warn', 'AI 调用成功率', ai.successRate + '%', '< ' + THRESHOLDS.successRateMin + '%', '看降级原因分布：超时则调大 timeout；降级期间业务由人工兜底。'));
    else alerts.push(alert('ok', 'AI 调用成功率', ai.successRate + '%', '≥ ' + THRESHOLDS.successRateMin + '%', '正常。'));

    if (total === 0) alerts.push(alert('ok', 'AI 平均响应时间', '无数据', '≤ ' + THRESHOLDS.avgLatencyMaxMs + ' ms', '尚无运行记录。'));
    else if (ai.avgLatencyAllMs > THRESHOLDS.avgLatencyMaxMs) alerts.push(alert('warn', 'AI 平均响应时间', ai.avgLatencyAllMs + ' ms', '> ' + THRESHOLDS.avgLatencyMaxMs + ' ms', '区分真实模型慢与降级等待被计入。'));
    else alerts.push(alert('ok', 'AI 平均响应时间', ai.avgLatencyAllMs + ' ms', '≤ ' + THRESHOLDS.avgLatencyMaxMs + ' ms', '正常。'));

    if (denied24 > THRESHOLDS.deniedOpsMax) alerts.push(alert('warn', '24h 越权拦截次数', denied24 + ' 次', '> ' + THRESHOLDS.deniedOpsMax + ' 次', '核查是否有账号被越权尝试。'));
    else alerts.push(alert('ok', '24h 越权拦截次数', denied24 + ' 次', '≤ ' + THRESHOLDS.deniedOpsMax + ' 次', '正常。'));

    if (pending > THRESHOLDS.pendingReviewMax) alerts.push(alert('warn', '待复核积压', pending + ' 条', '> ' + THRESHOLDS.pendingReviewMax + ' 条', '积压说明建议没落地，安排复核。'));
    else alerts.push(alert('ok', '待复核积压', pending + ' 条', '≤ ' + THRESHOLDS.pendingReviewMax + ' 条', '正常。'));

    var triggered = alerts.filter(function (a) { return a.triggered; });

    var byDay = {};
    runs.forEach(function (r) {
      if (r.created_at < now() - 14 * 86400000) return;
      var key = tsText(r.created_at).slice(0, 10);
      var o = byDay[key] || (byDay[key] = { date: key, total: 0, success: 0, fallback: 0, failed: 0, sum: 0 });
      o.total++;
      o[r.run_status === 'SUCCESS' ? 'success' : (r.run_status === 'FALLBACK' ? 'fallback' : 'failed')]++;
      o.sum += r.latency_ms || 0;
    });
    var byDayArr = Object.keys(byDay).sort().map(function (k) {
      var o = byDay[k];
      return { date: o.date, total: o.total, success: o.success, fallback: o.fallback, failed: o.failed, avgMs: Math.round(o.sum / o.total * 10) / 10, successRate: Math.round(o.success / o.total * 1000) / 10 };
    });
    var byHour = {};
    runs.forEach(function (r) {
      if (r.created_at < dayAgo) return;
      var h = pad(new Date(r.created_at).getHours());
      var o = byHour[h] || (byHour[h] = { hour: h, total: 0, success: 0, fallback: 0 });
      o.total++;
      o[r.run_status === 'SUCCESS' ? 'success' : 'fallback']++;
    });
    var byHourArr = Object.keys(byHour).sort().map(function (k) { return byHour[k]; });
    var recent = runs.slice(-12).map(function (r) {
      return { aiRunId: r.ai_run_id, targetId: r.target_id, status: r.run_status, latencyMs: r.latency_ms, source: r.source, at: tsText(r.created_at).slice(11) };
    });
    var first = DB.op_logs.length ? Math.min.apply(null, DB.op_logs.map(function (l) { return l.created_at; })) : 0;

    return {
      window: { from: first ? tsText(first) : '-', to: tsText(now()), scope: '当前数据库全部记录（趋势按天仅取近 14 天）' },
      ai: ai, review: review, security: security, thresholds: THRESHOLDS, alerts: alerts,
      alertSummary: { total: alerts.length, triggered: triggered.length, critical: triggered.filter(function (a) { return a.level === 'critical'; }).length, warn: triggered.filter(function (a) { return a.level === 'warn'; }).length },
      aiBySource: (function () {
        var out = {};
        ['real', 'mock', 'fault_injected'].forEach(function (k) {
          var sub = runs.filter(function (r) { return r.source === k; });
          var okn = sub.filter(function (r) { return r.run_status === 'SUCCESS'; }).length;
          out[k] = {
            total: sub.length, success: okn,
            fallback: sub.filter(function (r) { return r.run_status === 'FALLBACK'; }).length,
            failed: sub.filter(function (r) { return r.run_status === 'FAILED'; }).length,
            avgLatencyMs: sub.length ? Math.round(sub.reduce(function (s2, r) { return s2 + (r.latency_ms || 0); }, 0) / sub.length * 10) / 10 : 0,
            successRate: sub.length ? Math.round(okn / sub.length * 1000) / 10 : 0
          };
        });
        return out;
      })(),
      trend: { byDay: byDayArr, byHour: byHourArr, recentRuns: recent }
    };
  }

  /* ---------------- 路由 ---------------- */
  function respond(code, obj) {
    return new Response(JSON.stringify(obj), { status: code, headers: { 'Content-Type': 'application/json; charset=utf-8' } });
  }

  function handle(method, rawPath, body) {
    var u = currentUser();
    var url = new URL(rawPath, location.origin);
    var path = url.pathname;
    var q = url.searchParams;

    /* 登录 / 登出 / 当前身份 */
    if (path === '/api/login' && method === 'POST') {
      var username = String(body.username || '').trim(), password = String(body.password || '');
      var hit = null;
      for (var i = 0; i < DB.users.length; i++) if (DB.users[i].username === username && DB.users[i].password === password) hit = DB.users[i];
      if (!hit) {
        logOp(null, 'User', username || '-', 'LOGIN', null, null, 'FAILED', '账号或密码错误');
        save();
        return respond(401, { error: 'LOGIN_FAILED', message: '账号或密码错误' });
      }
      store(SKEY, hit.id);
      logOp({ id: hit.id, role: hit.role }, 'User', hit.id, 'LOGIN', null, null, 'SUCCESS', '');
      save();
      return respond(200, { user: { id: hit.id, name: hit.name, role: hit.role, title: hit.title } });
    }
    if (path === '/api/logout') {
      if (u) { logOp(u, 'User', u.id, 'LOGOUT', null, null, 'SUCCESS', ''); save(); }
      store(SKEY, null);
      return respond(200, { ok: true });
    }
    if (path === '/api/health') {
      return respond(200, {
        status: 'ok', db: 'ok', uptimeSec: Math.round(performance.now() / 1000),
        version: DB.version,
        counts: u ? { applications: DB.applications.length, op_logs: DB.op_logs.length, ai_runs: DB.ai_runs.length, ai_reviews: DB.ai_reviews.length } : undefined
      });
    }
    if (!u) return respond(401, { error: 'UNAUTHENTICATED', message: '请先登录' });

    if (path === '/api/me') {
      return respond(200, { user: u, perms: ROLE_PERMS[u.role] || [] });
    }

    /* 列表与详情 */
    if (path === '/api/applications') {
      var rows = DB.applications.filter(function (a) { return canView(u, a); });
      var items = rows.map(function (a) {
        var v = viewApp(u, a); v.permissions = permsFor(u, a); return v;
      });
      var payload = { items: items, visible: items.length };
      if (hasPerm(u, 'view_all')) payload.total = DB.applications.length;
      return respond(200, payload);
    }

    /* 新增候选人：与代码版同口径校验，初始阶段固定「简历待处理」 */
    if (path === '/api/applications' && method === 'POST') {
      if (!hasPerm(u, 'create_app')) {
        logOp(u, 'Application', '-', 'CREATE', null, null, 'DENIED', '角色无新增候选人权限');
        save();
        return respond(403, { error: 'FORBIDDEN', message: '当前角色无权新增候选人' });
      }
      body = body || {};
      var cname = String(body.candidateName || '').trim();
      var cphone = String(body.phone || '').trim();
      var cemail = String(body.email || '').trim();
      var cid = String(body.idCard || '').trim().toUpperCase();
      var cresume = String(body.resumeSummary || '').trim();
      var cnotes = String(body.notes || '').trim();
      var fail = '';
      if (!cname) fail = '请填写候选人姓名';
      else if (cname.length > 20) fail = '姓名过长：最多 20 字';
      else if (!/^1[3-9]\d{9}$/.test(cphone)) fail = '手机号格式不正确：需 11 位且以 13–19 开头（如 13800138000）';
      else if (cemail && !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(cemail)) fail = '邮箱格式不正确';
      else if (cid && !validIdCard(cid)) fail = '身份证号格式不正确：需 18 位、最后一位可为 X，且校验位要通过';
      else if (cresume.length < 10) fail = '简历摘要至少 10 个字，否则 AI 无法给出有效建议';
      else if (cresume.length > 2000) fail = '简历摘要过长：最多 2000 字';
      else if (cnotes.length > MAX_NOTE) fail = '备注过长：最多 200 字';
      if (fail) {
        logOp(u, 'Application', '-', 'CREATE', null, null, 'FAILED', fail);
        save();
        return respond(400, { error: 'BAD_REQUEST', message: fail, ok: false, id: null });
      }
      var dup = null;
      for (var di = 0; di < DB.applications.length; di++) {
        var da = DB.applications[di];
        if (da.phone === cphone && da.job_id === 'J001' && da.current_stage !== '已淘汰') { dup = da; break; }
      }
      var dupId = null;
      if (cid) {
        for (var dj = 0; dj < DB.applications.length; dj++) {
          var da2 = DB.applications[dj];
          if (da2.id_card === cid && da2.current_stage !== '已淘汰') { dupId = da2; break; }
        }
      }
      if (dupId) {
        var imsg = '该身份证号已有进行中的申请（' + dupId.id + '），请勿重复提交';
        logOp(u, 'Application', '-', 'CREATE', null, null, 'FAILED', imsg); save();
        return respond(409, { error: 'DUPLICATE', message: imsg, ok: false, id: null });
      }
      if (dup) {
        var dmsg = '该手机号已有进行中的申请（' + dup.id + '），请勿重复提交';
        logOp(u, 'Application', '-', 'CREATE', null, null, 'FAILED', dmsg);
        save();
        return respond(409, { error: 'DUPLICATE', message: dmsg, ok: false, id: null });
      }
      var maxNo = 0;
      DB.applications.forEach(function (a) {
        var mm = /^A(\d+)$/.exec(a.id || '');
        if (mm) maxNo = Math.max(maxNo, parseInt(mm[1], 10));
      });
      var newAppId = 'A' + String(maxNo + 1).padStart(3, '0');
      var t = now();
      DB.applications.push({
        id: newAppId, candidate_name: cname, phone: cphone, email: cemail, id_card: cid || null,
        resume_summary: cresume, job_id: 'J001', current_stage: '简历待处理',
        owner: 'HR-' + u.name, interviewer_id: null, eval_result: '', notes: cnotes,
        reject_reason: null, created_at: t, updated_at: t
      });
      var maxH = 0;
      DB.stage_history.forEach(function (h) { if (h.id > maxH) maxH = h.id; });
      DB.stage_history.push({ id: maxH + 1, app_id: newAppId, stage: '简历待处理', action: '创建申请', operator_id: u.id, operator_role: u.role, note: 'HR 手工新增', created_at: t });
      logOp(u, 'Application', newAppId, 'CREATE', null,
        { stage: '简历待处理', candidate: maskName(cname), phone: maskPhone(cphone), idCard: maskIdStr(cid) }, 'SUCCESS', '新增候选人');
      save();
      return respond(200, { message: '已新增候选人 ' + cname + '（' + newAppId + '），初始阶段「简历待处理」', ok: true, id: newAppId });
    }

    var mDetail = path.match(/^\/api\/applications\/([A-Za-z0-9]+)$/);
    if (mDetail && method === 'GET') {
      var app = byId(DB.applications, 'id', mDetail[1]);
      if (!app) return respond(404, { error: 'NOT_FOUND', message: '申请不存在' });
      if (!canView(u, app)) {
        logOp(u, 'Application', app.id, 'VIEW', null, null, 'DENIED', '无对象范围访问权限');
        save();
        return respond(403, { error: 'FORBIDDEN', message: '该申请不在你的可见范围内' });
      }
      logOp(u, 'Application', app.id, 'VIEW', null, null, 'SUCCESS', '查看申请详情与 AI 建议');
      save();
      var runs = DB.ai_runs.filter(function (r) { return r.target_id === app.id; })
        .sort(function (a, b) { return b.created_at - a.created_at; }).slice(0, 10);
      var reviews = DB.ai_reviews.filter(function (r) { return r.target_id === app.id; })
        .sort(function (a, b) { return b.created_at - a.created_at; });
      var latestOk = null;
      for (var j = 0; j < runs.length; j++) if (runs[j].run_status === 'SUCCESS') { latestOk = runs[j]; break; }
      return respond(200, {
        application: viewApp(u, app),
        permissions: permsFor(u, app),
        stageOrder: STAGES,
        history: DB.stage_history.filter(function (h) { return h.app_id === app.id; }).sort(function (a, b) { return a.id - b.id; }),
        aiRuns: runs.map(function (r) { return aiRunView(u, r); }),
        latestSuccess: latestOk ? aiRunView(u, latestOk) : null,
        reviews: reviews
      });
    }

    /* 面试评估：仅本人负责的申请，写入 eval_result 并留 EVALUATE 日志 */
    var mEval = path.match(/^\/api\/applications\/([A-Za-z0-9]+)\/evaluate$/);
    if (mEval && method === 'POST') {
      var ae = byId(DB.applications, 'id', mEval[1]);
      if (!ae) return respond(404, { error: 'NOT_FOUND', message: '申请不存在' });
      if (!hasPerm(u, 'evaluate')) {
        logOp(u, 'Application', ae.id, 'EVALUATE', null, null, 'DENIED', '角色无面试评估权限'); save();
        return respond(403, { error: 'FORBIDDEN', message: '当前角色无权提交面试评估' });
      }
      if (!canView(u, ae)) {
        logOp(u, 'Application', ae.id, 'EVALUATE', null, null, 'DENIED', '对象范围外'); save();
        return respond(403, { error: 'FORBIDDEN', message: '该申请不在你的可见范围内' });
      }
      if (TERMINAL.indexOf(ae.current_stage) >= 0) {
        return respond(409, { message: '申请已处于终态，不再接受面试评估', ok: false });
      }
      var etxt = String((body && body.comment) || '').trim();
      if (etxt.length < 5) return respond(400, { message: '评估意见至少 5 个字', ok: false });
      if (etxt.length > 500) return respond(400, { message: '评估意见过长：最多 500 字', ok: false });
      var esafe = maskText(etxt), eold = ae.eval_result || '';
      ae.eval_result = esafe;
      logOp(u, 'Application', ae.id, 'EVALUATE', { evalResult: eold }, { evalResult: esafe }, 'SUCCESS', '提交面试评估');
      save();
      return respond(200, { message: '面试评估已保存', ok: true });
    }

    /* 推进 */
    var mStage = path.match(/^\/api\/applications\/([A-Za-z0-9]+)\/stage$/);
    if (mStage && method === 'POST') {
      var a2 = byId(DB.applications, 'id', mStage[1]);
      if (!a2) return respond(404, { error: 'NOT_FOUND' });
      if (!hasPerm(u, 'advance')) {
        logOp(u, 'Application', a2.id, 'CHANGE_STAGE', null, null, 'DENIED', '角色无推进权限'); save();
        return respond(403, { error: 'FORBIDDEN', message: '当前角色无权推进申请阶段' });
      }
      if (!canView(u, a2)) {
        logOp(u, 'Application', a2.id, 'CHANGE_STAGE', null, null, 'DENIED', '对象范围外'); save();
        return respond(403, { error: 'FORBIDDEN', message: '该申请不在你的可见范围内' });
      }
      var to = String(body.toStage || ''), note = String(body.note || '');
      if (note.length > MAX_NOTE) return respond(400, { message: '推进备注过长：最多 ' + MAX_NOTE + ' 字，当前 ' + note.length + ' 字', ok: false });
      if (TERMINAL.indexOf(a2.current_stage) >= 0) return respond(409, { message: '申请已处于终态（' + a2.current_stage + '），不能再推进', ok: false });
      if (to === a2.current_stage) return respond(409, { message: '目标阶段与当前阶段相同，请勿重复提交', ok: false });
      var idx2 = STAGES.indexOf(a2.current_stage);
      var expect = idx2 + 1 < STAGES.length ? STAGES[idx2 + 1] : null;
      if (to !== expect) return respond(400, { message: '不允许跳阶：当前「' + a2.current_stage + '」只能推进到「' + expect + '」', ok: false });
      var before2 = a2.current_stage;
      a2.current_stage = to; a2.updated_at = now();
      DB.stage_history.push({ id: (DB.stage_history.length ? Math.max.apply(null, DB.stage_history.map(function (h) { return h.id; })) : 0) + 1, app_id: a2.id, stage: to, action: '推进阶段', operator_id: u.id, operator_role: u.role, note: maskText(note), created_at: now() });
      logOp(u, 'Application', a2.id, 'CHANGE_STAGE', { stage: before2 }, { stage: to }, 'SUCCESS', note);
      save();
      return respond(200, { message: '已推进到「' + to + '」', ok: true });
    }

    /* 淘汰 */
    var mRej = path.match(/^\/api\/applications\/([A-Za-z0-9]+)\/reject$/);
    if (mRej && method === 'POST') {
      var a3 = byId(DB.applications, 'id', mRej[1]);
      if (!a3) return respond(404, { error: 'NOT_FOUND' });
      if (!hasPerm(u, 'reject')) {
        logOp(u, 'Application', a3.id, 'REJECT', null, null, 'DENIED', '角色无淘汰权限'); save();
        return respond(403, { error: 'FORBIDDEN', message: '当前角色无权淘汰申请' });
      }
      if (TERMINAL.indexOf(a3.current_stage) >= 0) return respond(409, { message: '申请已处于终态（' + a3.current_stage + '），不能重复淘汰', ok: false });
      var code = String(body.reasonCode || '其他').trim(), reason = String(body.reason || '');
      if (code.length > MAX_CODE) return respond(400, { message: '淘汰原因类型过长：最多 ' + MAX_CODE + ' 字', ok: false });
      if (reason.trim().length < 4) return respond(400, { message: '淘汰原因至少填写 4 个字', ok: false });
      if (reason.length > MAX_REASON) return respond(400, { message: '淘汰原因过长：最多 ' + MAX_REASON + ' 字', ok: false });
      var before3 = a3.current_stage;
      a3.current_stage = '已淘汰';
      a3.reject_reason = code + '：' + maskText(reason.trim());
      a3.updated_at = now();
      DB.stage_history.push({ id: (DB.stage_history.length ? Math.max.apply(null, DB.stage_history.map(function (h) { return h.id; })) : 0) + 1, app_id: a3.id, stage: '已淘汰', action: '淘汰', operator_id: u.id, operator_role: u.role, note: maskText(code + '：' + reason), created_at: now() });
      logOp(u, 'Application', a3.id, 'REJECT', { stage: before3 }, { stage: '已淘汰', reason: code }, 'SUCCESS', reason);
      save();
      return respond(200, { message: '已淘汰并记录原因', ok: true });
    }

    /* AI 运行 */
    var mAi = path.match(/^\/api\/applications\/([A-Za-z0-9]+)\/ai-run$/);
    if (mAi && method === 'POST') {
      var a4 = byId(DB.applications, 'id', mAi[1]);
      if (!a4) return respond(404, { error: 'NOT_FOUND' });
      if (!hasPerm(u, 'run_ai')) {
        logOp(u, 'Application', a4.id, 'RUN_AI', null, null, 'DENIED', '角色无触发 AI 权限'); save();
        return respond(403, { error: 'FORBIDDEN', message: '当前角色无权触发 AI 分析' });
      }
      if (TERMINAL.indexOf(a4.current_stage) >= 0) return respond(409, { error: 'TERMINAL', message: '申请已终态，无需再执行 AI 分析' });
      var rec = runAi(u, a4);
      logOp(u, 'Application', a4.id, 'RUN_AI', null, { aiRunId: rec.ai_run_id, status: rec.run_status }, 'SUCCESS', 'AI 运行完成（静态版规则引擎）');
      save();
      return respond(200, {
        run: {
          aiRunId: rec.ai_run_id, targetId: rec.target_id, status: rec.run_status, source: rec.source,
          outputType: rec.output_type, issueType: rec.issue_type, faultMode: rec.fault_mode,
          latencyMs: rec.latency_ms, result: JSON.parse(rec.output_result), promptVersion: rec.prompt_version
        },
        message: rec.run_status === 'SUCCESS' ? 'AI 分析完成' : 'AI 不可用，已降级为规则建议'
      });
    }

    /* 人工复核 */
    var mRv = path.match(/^\/api\/ai-runs\/([A-Za-z0-9]+)\/review$/);
    if (mRv && method === 'POST') {
      if (!hasPerm(u, 'review')) {
        logOp(u, 'AiRun', mRv[1], 'REVIEW_AI', null, null, 'DENIED', '角色无复核权限'); save();
        return respond(403, { error: 'FORBIDDEN', message: '当前角色无权复核 AI 建议' });
      }
      var run = byId(DB.ai_runs, 'ai_run_id', mRv[1]);
      if (!run) return respond(404, { error: 'NOT_FOUND', message: 'AI 运行记录不存在' });
      var decision = String(body.decision || ''), comment = String(body.comment || '');
      if (decision !== 'ADOPT' && decision !== 'REJECT') return respond(400, { message: 'decision 只能是 ADOPT 或 REJECT', ok: false });
      if (!String(run.output_result || '').trim()) return respond(409, { message: '本次运行没有可采纳的 AI 建议（无有效输出），请按人工流程处理业务，无需在此复核', ok: false });
      if (comment.length > MAX_COMMENT) return respond(400, { message: '复核意见过长：最多 ' + MAX_COMMENT + ' 字', ok: false });
      if (decision === 'REJECT' && !comment.trim()) return respond(400, { message: '不采纳必须填写原因', ok: false });
      var dup = DB.ai_reviews.some(function (v) { return v.ai_run_id === run.ai_run_id && v.operator_id === u.id; });
      if (dup) return respond(409, { message: '该运行结果已复核过，请勿重复提交', ok: false });
      var edited = String(body.editedResult || '');
      var d = diffText(run.output_result, edited);
      DB.ai_reviews.push({
        review_id: newId('REV'), ai_run_id: run.ai_run_id, target_id: run.target_id,
        decision: decision, comment: maskText(comment), edited_result: maskText(edited),
        edited_diff: JSON.stringify(d),
        operator_id: u.id, operator_role: u.role, created_at: now()
      });
      logOp(u, 'AiRun', run.ai_run_id, 'REVIEW_AI', { decision: null }, { decision: decision }, 'SUCCESS', comment);
      save();
      return respond(200, { message: '复核结果已保存（不覆盖 AI 原始输出）' + (d.changed ? '；人工修改已单独留存' : ''), ok: true });
    }

    /* 日志 */
    if (path === '/api/logs') {
      if (!(hasPerm(u, 'view_logs') || u.role === 'HR')) {
        logOp(u, 'System', 'logs', 'VIEW_LOGS', null, null, 'DENIED', '角色无日志查看权限'); save();
        return respond(403, { error: 'FORBIDDEN', message: '当前角色无权查看操作日志与运行记录' });
      }
      var limit = parseInt(q.get('limit') || '50', 10);
      if (isNaN(limit)) return respond(400, { error: 'BAD_LIMIT', message: 'limit 必须是 1-200 的整数' });
      limit = Math.max(1, Math.min(limit, 200));
      var kind = q.get('type') || 'op';
      if (['op', 'ai', 'review'].indexOf(kind) < 0) return respond(400, { error: 'BAD_TYPE', message: 'type 只能是 op / ai / review' });
      var src = kind === 'ai' ? DB.ai_runs : (kind === 'review' ? DB.ai_reviews : DB.op_logs);
      var exclude = (q.get('exclude') || '').toUpperCase();
      var list = src.slice().sort(function (a, b) { return b.created_at - a.created_at; });
      if (kind === 'op' && exclude === 'VIEW') list = list.filter(function (l) { return l.action !== 'VIEW'; });
      return respond(200, { items: list.slice(0, limit), type: kind });
    }

    if (path === '/api/metrics') return respond(200, metrics());

    /* 管理 */
    if (path === '/api/admin/settings') {
      if (!hasPerm(u, 'admin_ops')) return respond(403, { error: 'FORBIDDEN' });
      return respond(200, {
        faultMode: DB.settings.fault_mode || 'none',
        aiConfigured: false,
        model: '（静态演示版：本地规则引擎，不调用真实模型）',
        baseUrl: '（未配置）'
      });
    }
    if (path === '/api/backups') {
      if (!hasPerm(u, 'admin_ops')) return respond(403, { error: 'FORBIDDEN' });
      return respond(200, { items: DB.backups.slice() });
    }
    if (path === '/api/admin/fault' && method === 'POST') {
      if (!hasPerm(u, 'admin_ops')) return respond(403, { error: 'FORBIDDEN' });
      var mode = String(body.mode || 'none');
      if (['none', 'fail', 'timeout', 'badjson', 'missing'].indexOf(mode) < 0) return respond(400, { error: 'BAD_MODE' });
      var old = DB.settings.fault_mode || 'none';
      DB.settings.fault_mode = mode;
      logOp(u, 'System', 'fault_mode', 'SET_FAULT', { mode: old }, { mode: mode }, 'SUCCESS', '');
      save();
      return respond(200, { mode: mode });
    }
    if (path === '/api/admin/backup' && method === 'POST') {
      if (!hasPerm(u, 'admin_ops')) return respond(403, { error: 'FORBIDDEN' });
      var d = new Date();
      var name = 'f4_backup_' + d.getFullYear() + pad(d.getMonth() + 1) + pad(d.getDate()) + '_' +
        pad(d.getHours()) + pad(d.getMinutes()) + pad(d.getSeconds()) + '_' + String(d.getMilliseconds()).padStart(3, '0') + '.db';
      DB.backups.push(name);
      logOp(u, 'System', name, 'BACKUP', null, { file: name }, 'SUCCESS', '');
      save();
      return respond(200, { file: name, size: 0, sha256: '（静态演示版不生成真实文件）', path: '（浏览器内模拟）' });
    }
    if (path === '/api/admin/restore-verify' && method === 'POST') {
      if (!hasPerm(u, 'admin_ops')) return respond(403, { error: 'FORBIDDEN' });
      var f = String(body.file || '');
      if (!/^f4_backup_\d{8}_\d{6}(_\d{3})?\.db$/.test(f)) return respond(400, { error: 'BAD_FILE', message: '备份文件名不合法' });
      if (DB.backups.indexOf(f) < 0) return respond(404, { error: 'NOT_FOUND', message: '备份文件不存在' });
      var counts = { applications: DB.applications.length, op_logs: DB.op_logs.length, ai_runs: DB.ai_runs.length, ai_reviews: DB.ai_reviews.length };
      logOp(u, 'System', f, 'RESTORE_VERIFY', null, { restored: counts, matched: true }, 'SUCCESS', '');
      save();
      return respond(200, { file: f, integrity: 'ok', restoredCounts: counts, liveCounts: counts, matched: true, logDelta: 0, lastLog: null, restorePath: '（浏览器内模拟）' });
    }

    return respond(404, { error: 'NOT_FOUND' });
  }

  /* ---------------- 拦截 fetch ---------------- */
  var realFetch = window.fetch ? window.fetch.bind(window) : null;
  window.fetch = function (input, init) {
    var url = typeof input === 'string' ? input : ((input && input.url) || '');
    var path = url.replace(location.origin, '');
    if (path.indexOf('/api/') !== 0) {
      return realFetch ? realFetch(input, init) : Promise.reject(new Error('no fetch'));
    }
    var method = ((init && init.method) || 'GET').toUpperCase();
    var body = {};
    if (init && typeof init.body === 'string' && init.body) {
      try { body = JSON.parse(init.body) || {}; } catch (e) { body = {}; }
    }
    return new Promise(function (resolve) {
      setTimeout(function () {
        var res;
        try { res = handle(method, path, body); } catch (e) {
          console.error('[mock] 处理异常', e);
          res = respond(500, { error: 'INTERNAL', message: '演示版处理异常：' + e.message });
        }
        resolve(res);
      }, 120 + Math.random() * 220);
    });
  };

  console.log('[F4 静态演示版] Mock API 已启用，数据存于 localStorage；点右下角可重置。');
})();
