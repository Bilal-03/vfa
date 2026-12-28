/**
 * stock_dashboard.js  — Fixed version
 * Fixes: chart rendering, news format, logo display, cleaner UI
 */

const StockDashboard = (() => {
    let _symbol = '';
    let _refreshTimer = null;
    let _chart = null;
    let _chartRO = null;
    let _currentTF = '3M';
    let _metricQuality = {};
    let _chartType = 'area'; // 'area' or 'candle'

    const $id = id => document.getElementById(id);
    const newsEsc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    const safeUrl = url => /^https?:\/\//i.test(String(url || '').trim()) ? String(url).trim() : '';
    const isCryptoPair = sym => /^[A-Z0-9]{2,10}-(USD|INR|EUR|GBP|JPY|USDT|BTC|ETH)$/.test(String(sym || '').toUpperCase().trim());
    const fmt = (v, d=2) => v == null ? '—' : parseFloat(v).toLocaleString('en-IN', {minimumFractionDigits:d, maximumFractionDigits:d});
    const fmtPct = v => v == null ? '—' : (v>=0?'+':'') + parseFloat(v).toFixed(2) + '%';
    const fmtLarge = (v, currency='INR') => {
        if (currency==='USD') return v==null?'—':'$'+Intl.NumberFormat('en-US',{notation:'compact',maximumFractionDigits:2}).format(v);
        if (v == null) return '—';
        const n = Math.abs(parseFloat(v));
        const sign = parseFloat(v) < 0 ? '-' : '';
        if (n >= 1e12) return sign + '₹' + (n/1e12).toFixed(2) + 'T';
        if (n >= 1e9)  return sign + '₹' + (n/1e9).toFixed(2) + 'B';
        if (n >= 1e7)  return sign + '₹' + (n/1e7).toFixed(2) + 'Cr';
        if (n >= 1e5)  return sign + '₹' + (n/1e5).toFixed(2) + 'L';
        return sign + '₹' + fmt(n);
    };
    const pctOf = v => v == null ? '—' : (parseFloat(v)*100).toFixed(2) + '%';
    const fmtVol = (v, currency='INR') => {
        if (v == null) return '—';
        const n = Number(v);
        if (!Number.isFinite(n)) return '—';
        if (currency === 'USD') {
            if (n >= 1e9) return (n/1e9).toFixed(2)+'B';
            if (n >= 1e6) return (n/1e6).toFixed(2)+'M';
            if (n >= 1e3) return (n/1e3).toFixed(1)+'K';
            return Math.round(n).toString();
        }
        if (n >= 1e7) return (n/1e7).toFixed(2)+'Cr';
        if (n >= 1e5) return (n/1e5).toFixed(2)+'L';
        if (n >= 1e3) return (n/1e3).toFixed(1)+'K';
        return Math.round(n).toString();
    };
    const isReviewRestricted = () => false;

    // ── Skeleton ─────────────────────────────────────────────────────────────
    function showSkeleton() {
        const d = $id('stock-dashboard');
        if (!d) return;
        d.innerHTML = `
        <div class="si-header" style="gap:16px;display:flex;align-items:center;padding:20px;border-radius:16px;margin-bottom:14px;">
            <div class="si-skel-block" style="width:52px;height:52px;border-radius:14px;flex-shrink:0;"></div>
            <div style="flex:1;display:flex;flex-direction:column;gap:8px;">
                <div class="si-skel-block" style="width:50%;height:18px;border-radius:6px;"></div>
                <div class="si-skel-block" style="width:30%;height:13px;border-radius:6px;"></div>
            </div>
            <div style="display:flex;flex-direction:column;gap:8px;align-items:flex-end;">
                <div class="si-skel-block" style="width:110px;height:26px;border-radius:6px;"></div>
                <div class="si-skel-block" style="width:80px;height:13px;border-radius:6px;"></div>
            </div>
        </div>
        <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-bottom:14px;">
            ${[1,2,3,4].map(()=>`<div class="si-skel-block" style="height:58px;border-radius:12px;"></div>`).join('')}
        </div>
        <div class="si-skel-block" style="height:300px;border-radius:16px;margin-bottom:14px;"></div>
        <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:10px;">
            ${[1,2,3,4,5,6,7,8].map(()=>`<div class="si-skel-block" style="height:72px;border-radius:12px;"></div>`).join('')}
        </div>`;
    }

    // ── Regular market hours helper (exchange-local timezone) ─────────────────────
    function isMarketOpen() {
        try {
            const now = new Date();
            // Convert to IST (UTC+5:30)
            const indian = _symbol.endsWith('.NS') || _symbol.endsWith('.BO');
            const ist = new Date(now.toLocaleString('en-US', { timeZone: indian?'Asia/Kolkata':'America/New_York' }));
            const day = ist.getDay(); // 0=Sun, 6=Sat
            if (day === 0 || day === 6) return false;
            const mins = ist.getHours() * 60 + ist.getMinutes();
            return indian ? mins >= 555 && mins <= 930 : mins >= 570 && mins <= 960; // 9:15 = 555, 15:30 = 930
        } catch (e) {
            return false; // unknown market state
        }
    }

    // ── Load ─────────────────────────────────────────────────────────────────
    // ── Symbol resolver ───────────────────────────────────────────────────────
    // Known US tickers that should NOT get .NS appended
    const _US_TICKERS = new Set([
        'AAPL','MSFT','GOOGL','GOOG','AMZN','META','TSLA','NVDA','NFLX','AMD',
        'INTC','JPM','BAC','V','MA','WMT','DIS','UBER','LYFT','SNAP','TWTR',
        'BABA','JD','PDD','NIO','XPEV','BIDU','IBM','ORCL','CRM','ADBE','NOW',
        'PYPL','SQ','COIN','HOOD','SHOP','SPOT','ZM','DOCU','PLTR','RBLX','ABNB',
        'DASH','RIVN','LCID','F','GM','GE','BA','CAT','MMM','XOM','CVX','PFE',
        'JNJ','MRK','ABBV','LLY','UNH','AMGN','GILD','BIIB','MRNA','BRK.B','BRK.A',
        'GS','MS','C','WFC','USB','PNC','AXP','COF','SCHW','BLK','SPGI',
        'KO','PEP','MCD','SBUX','YUM','CMG','NKE','LULU','TGT','HD','LOW',
        'COST','TJX','ETSY','EBAY','NKLA','AMC','GME','BB','NOK',
        'SPY','QQQ','VTI','IWM','GLD','SLV','USO',
    ]);

    function resolveSymbol(raw) {
        let s = raw.toUpperCase().trim();
        if (s.includes('.')) return s;
        if (/^[A-Z0-9]{2,10}-(USD|INR|EUR|GBP|JPY|USDT|BTC|ETH)$/.test(s)) return s;
        if (/^[A-Z]{1,5}-[A-Z]$/.test(s)) return s;
        if (_US_TICKERS.has(s)) return s;
        return s + '.NS';
    }

    function load(symbol) {
        _symbol = resolveSymbol(symbol);
        _currentTF = '3M';
        stopAutoRefresh();
        showSkeleton();

        const inp = document.getElementById('fh-search-input');
        if (inp) inp.value = _symbol;

        fetch(`/si/dashboard?symbol=${encodeURIComponent(_symbol)}`)
            .then(r => r.json())
            .then(data => {
                if (data.error) { showError(data.error); return; }
                renderDashboard(data);
                loadChart(_symbol, _currentTF);
                loadNews(_symbol);
                if (typeof StockInsights !== 'undefined') StockInsights.mount(_symbol);
                // Only auto-refresh during market hours — saves Yahoo API calls
                if (isMarketOpen()) {
                    _refreshTimer = setInterval(refreshQuote, 120000); // 2 min (was 30 s)
                }
            })
            .catch(e => showError('Network error: ' + e.message));
    }

    // ── Render ────────────────────────────────────────────────────────────────
    function renderDashboard(data) {
        const { profile, quote, metrics, analyst } = data;
        const fields = metrics.data_quality?.fields || {};
        _metricQuality = Object.fromEntries(Object.entries({'Market Cap':'market_cap','PE Ratio':'pe_ratio','52W High':'week52_high','52W Low':'week52_low','ROE':'roe','Beta':'beta','Div Yield':'dividend_yield','Price/Book':'price_to_book','Debt/Equity':'debt_equity'}).map(([label,key])=>[label,fields[key]]));
        const d = $id('stock-dashboard');
        if (!d) return;

        const up  = (quote.change || 0) >= 0;
        const ccy = (quote.currency || profile.currency) === 'USD' ? 'USD' : 'INR';
        const sym = ccy === 'USD' ? '$' : '₹';

        // Logo: pass Finnhub/profile logo through; skip Parqet for crypto pairs to prevent 404 console errors.
        const directLogo = isCryptoPair(_symbol) ? '' : (profile.logo || '');
        const logoHtml = (typeof window.renderStockSquircle === 'function')
            ? window.renderStockSquircle(_symbol, profile.name, '54px', '14px', directLogo)
            : (function() {
                const s = (_symbol || '').toUpperCase().trim();
                const isUS = _US_TICKERS.has(s) || isCryptoPair(s) || /^[A-Z]{1,5}-[A-Z]$/.test(s);
                const parqetSym = s.endsWith('.NS') ? s : (s.endsWith('.BO') ? s.replace('.BO', '.NS') : (isUS ? s : s + '.NS'));
                const src = isCryptoPair(s) ? '' : (profile.logo || `https://assets.parqet.com/logos/symbol/${parqetSym}`);
                const dom = profile.logo_domain || '';
                const gFavicon = dom ? `https://www.google.com/s2/favicons?domain=${dom}&sz=128` : '';
                const ddgFavicon = dom ? `https://icons.duckduckgo.com/ip3/${dom}.ico` : '';
                const uid = 'si_lg_' + Date.now();
                const fbId = 'si_fb_' + Date.now();
                const init = (profile.name || s).split(' ').filter(Boolean).slice(0, 2).map(w=>w[0]).join('').toUpperCase() || s.slice(0,2);
                if (!src) {
                    return `<div style="position:relative;width:54px;height:54px;flex-shrink:0;">
                        <div class="si-logo-fb" id="${fbId}" style="display:flex;width:54px;height:54px;border-radius:14px;background:linear-gradient(135deg,#6366f1,#8b5cf6);color:#fff;font-weight:800;font-size:20px;align-items:center;justify-content:center;">${newsEsc(init)}</div>
                    </div>`;
                }
                let err = ``;
                if (gFavicon) {
                    err = `this.onerror=function(){this.onerror=function(){this.style.display='none';document.getElementById('${fbId}').style.display='flex';};this.src='${ddgFavicon}';};this.src='${gFavicon}';`;
                } else {
                    err = `this.style.display='none';document.getElementById('${fbId}').style.display='flex';`;
                }
                return `<div style="position:relative;width:54px;height:54px;flex-shrink:0;">
                    <img src="${newsEsc(src)}" id="${uid}" class="si-logo"
                         style="width:54px;height:54px;border-radius:14px;object-fit:contain;background:#fff;border:1px solid #e2e8f0;padding:5px;display:block;box-shadow:0 2px 8px rgba(0,0,0,0.06);"
                         onerror="${err}">
                    <div class="si-logo-fb" id="${fbId}" style="display:none;width:54px;height:54px;border-radius:14px;background:linear-gradient(135deg,#6366f1,#8b5cf6);color:#fff;font-weight:800;font-size:20px;align-items:center;justify-content:center;">${newsEsc(init)}</div>
                </div>`;
            })();

        d.innerHTML = `

        <!-- ── HEADER ── -->
        <div class="si-header">
            <div class="si-logo-wrap">
                ${logoHtml}
            </div>
            <div class="si-header-text">
                <div class="si-company-name">${newsEsc(profile.name || _symbol)}</div>
                ${qualityNote(profile.data_quality?.fields?.name)}
                <div class="si-badges">
                    <span class="si-badge">${newsEsc(_symbol)}</span>
                    ${profile.sector && profile.sector !== 'N/A' ? `<span class="si-badge">${newsEsc(profile.sector)}</span>` : ''}
                </div>
            </div>
            <div class="si-price-block">
                <div class="si-big-price" id="si-price">${sym}${fmt(quote.current)}</div>
                <div class="si-price-change ${up?'si-up':'si-down'}" id="si-change">
                    ${up?'▲':'▼'} ${Math.abs(quote.change||0).toFixed(2)} (${fmtPct(quote.change_pct)})
                </div>
                <div id="si-price-quality">${qualityNote(quote.data_quality?.fields?.current)}</div>
                <div class="si-live-dot">
                    ${isMarketOpen()
                        ? `<span class="si-dot"></span> Regular trading hours · quotes may be delayed`
                        : `<span style="color:#94a3b8;font-size:10px;">⏸ Market closed · data as of last session</span>`
                    }
                </div>
                <div style="display:flex;gap:6px;margin-top:10px;flex-wrap:wrap;">
                    <button class="si-portfolio-btn"
                        onclick="if(typeof FinTracker !== 'undefined') { FinTracker.openAddHolding('${_symbol.replace('.NS','').replace('.BO','')}'); }">
                        <i class="fas fa-plus"></i> Add to Portfolio
                    </button>
                </div>
            </div>
        </div>

        <!-- ── QUOTE BAR ── -->
        <div class="si-quote-bar">
            ${qi('Open',       sym+fmt(quote.open))}
            ${qi('Prev Close', sym+fmt(quote.prev_close))}
            ${qi('Day High',   sym+fmt(quote.high), 'si-up')}
            ${qi('Day Low',    sym+fmt(quote.low),  'si-down')}
            ${qi('Volume',     fmtVol(quote.volume, ccy))}
            ${qi(quote.data_quality?.fields?.avg_volume?.calculation ? '20-session Avg Volume' : 'Avg Volume', fmtVol(quote.avg_volume, ccy), '', quote.data_quality?.fields?.avg_volume)}
        </div>

        <!-- ── PRICE CHART ── -->
        <div class="si-card">
            <div class="si-card-header">
                <div class="si-card-title"><i class="fas fa-chart-area"></i> Price Chart</div>
                <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
                    <div class="si-chart-type-bar">
                        <button class="si-ct-btn active" id="si-ct-area" onclick="StockDashboard.setChartType('area')"><i class="fas fa-chart-area"></i> Area</button>
                        <button class="si-ct-btn" id="si-ct-candle" onclick="StockDashboard.setChartType('candle')"><i class="fas fa-chart-bar"></i> Candle</button>
                    </div>
                    <div class="si-tf-bar">
                        ${['1D','1W','1M','3M','6M','1Y','5Y','MAX'].map(tf =>
                            `<button class="si-tf-btn${tf===_currentTF?' active':''}" onclick="StockDashboard.changeTimeframe('${tf}')">${tf}</button>`
                        ).join('')}
                    </div>
                </div>
            </div>
            <div id="si-chart-container" style="height:320px;width:100%;position:relative;"></div>
            <div id="si-chart-quality"></div>
        </div>

        <!-- ── KEY METRICS ── -->
        <div class="si-section-title"><i class="fas fa-chart-pie"></i> Key Metrics</div>
        <div class="si-metrics-grid">
            ${mc('Market Cap',   fmtLarge(metrics.market_cap || profile.market_cap, quote.currency || profile.currency))}
            ${mc('PE Ratio',     fmt(metrics.pe_ratio))}
            ${mc('52W High',     metrics.week52_high != null ? sym+fmt(metrics.week52_high) : '—', 'si-up')}
            ${mc('52W Low',      metrics.week52_low  != null ? sym+fmt(metrics.week52_low)  : '—', 'si-down')}
            ${mc('ROE',          metrics.roe != null ? pctOf(metrics.roe) : '—')}
            ${mc('Beta',         fmt(metrics.beta))}
            ${mc('Div Yield',    metrics.dividend_yield != null ? pctOf(metrics.dividend_yield) : '—')}
            ${mc('Price/Book',   fmt(metrics.price_to_book))}
            ${mc('Debt/Equity',  fmt(metrics.debt_equity))}
        </div>

        <!-- ── EXPLAINABLE STOCK INSIGHTS ── -->
        <div id="si-insights-container" style="margin-bottom:14px;"></div>

        <!-- ── ANALYST + NEWS ── -->
        <div class="si-two-col">
            <div class="si-card si-analyst-card">
                <div class="si-card-title"><i class="fas fa-users"></i> Analyst Ratings</div>
                <div id="si-analyst-container">
                    ${renderAnalyst(analyst, sym, quote.current)}
                </div>
            </div>
            <div class="si-card">
                <div class="si-card-title"><i class="fas fa-newspaper"></i> Latest News</div>
                <div id="si-news-container">
                    <div class="si-loading-sm"><i class="fas fa-spinner fa-spin"></i> Loading news…</div>
                </div>
            </div>
        </div>

        <!-- ── COMPANY ABOUT ── -->
        ${profile.description ? `
        <div class="si-card">
            <div class="si-card-title"><i class="fas fa-building"></i> About ${newsEsc(profile.name||_symbol)}</div>
            <p class="si-about-text">${newsEsc(profile.description)}</p>
            <div class="si-about-grid">
                ${profile.industry && profile.industry !== 'N/A' ? `<div class="si-about-item"><span>Industry</span><strong>${newsEsc(profile.industry)}</strong></div>` : ''}
                ${profile.country && profile.country !== 'N/A' ? `<div class="si-about-item"><span>Country</span><strong>${newsEsc(profile.country)}</strong></div>` : ''}
                ${profile.employees ? `<div class="si-about-item"><span>Employees</span><strong>${parseInt(profile.employees).toLocaleString(ccy === 'USD' ? 'en-US' : 'en-IN')}</strong></div>` : ''}
                ${safeUrl(profile.web_url) ? `<div class="si-about-item"><span>Website</span><a href="${newsEsc(safeUrl(profile.web_url))}" target="_blank" rel="noopener noreferrer" class="si-link">${newsEsc(safeUrl(profile.web_url).replace(/^https?:\/\//,''))}</a></div>` : ''}
            </div>
        </div>` : ''}
        `;
    }

    function qualityNote(meta) {
        if (!meta) return '';
        const reasons = {permission_denied:'Provider access is unavailable for this data',plan_restricted:'This endpoint requires a higher provider plan',rate_limited:'Provider request limit reached',timeout:'Provider timed out',missing_coverage:'Provider has not supplied this field',provider_unavailable:'Provider temporarily unavailable',incomplete_52_week_coverage:'A complete 52-week price history is unavailable',history_too_old:'Price history is more than seven days old',statement_too_old:'Financial statement data is too old',incomplete_volume_history:'20 complete volume sessions are unavailable',benchmark_unavailable:'Benchmark history unavailable',insufficient_aligned_history:'At least 120 aligned daily returns are required',zero_benchmark_variance:'Benchmark prices have insufficient variation'};
        const parts = [];
        if (meta.freshness === 'unavailable') parts.push(reasons[meta.reason] || 'Data unavailable');
        else {
            if (meta.freshness === 'stale' || meta.reason) parts.push('Last available value');
            if (meta.observation_date) {
                parts.push((meta.observation_kind === 'financial_statement' ? 'Fiscal period ending ' : 'Observed ') + meta.observation_date);
            } else {
                parts.push('Observation date not supplied');
            }
        }
        if (meta.source) parts.push(meta.source);
        if (meta.fetched_at) parts.push('Retrieved '+new Date(meta.fetched_at).toLocaleString());
        if (meta.calculation) parts.push(meta.calculation);
        if (meta.benchmark) parts.push('Benchmark: '+meta.benchmark);
        return '<p class="sii-small si-data-quality">'+parts.map(newsEsc).join(' · ')+'</p>';
    }

    function qi(label, val, cls='', meta=null) {
        return `<div class="si-quote-item">
            <div class="si-quote-label">${label}</div>
            <div class="si-quote-val ${cls}">${val}</div>${meta ? `<details><summary class="sii-small">Source and date</summary>${qualityNote(meta)}</details>` : ''}
        </div>`;
    }

    function mc(label, val, cls='') {
        const help = {'Market Cap':'Total market value of outstanding shares.', 'PE Ratio':'Share price relative to trailing earnings per share; negative earnings can make comparison unhelpful.', '52W High':'Highest quoted price during the past 52 weeks.', '52W Low':'Lowest quoted price during the past 52 weeks.', 'ROE':'Net income relative to shareholder equity; high leverage can increase it.', 'Beta':'Historical sensitivity to a market benchmark; it is not a guaranteed future risk measure.', 'Div Yield':'Annual dividends relative to share price; dividends can change.', 'Price/Book':'Share price relative to book value per share.', 'Debt/Equity':'Debt relative to shareholder equity; interpretation depends on the sector.'};
        return `<div class="si-metric-card">
            <details><summary class="si-metric-label">${label} ⓘ</summary><p class="sii-small">${help[label]||'Provider-reported financial measure; compare its reporting period and sector context.'}</p>${qualityNote(_metricQuality[label])}</details>
            <div class="si-metric-val ${cls}">${val == null ? '—' : val}</div>
        </div>`;
    }

    // ── Analyst ───────────────────────────────────────────────────────────────
    function renderAnalyst(a, sym, current) {
        const total = a.total || 0;
        const analystCount = a.analyst_count || 0;
        const consensus = a.consensus || 'N/A';
        if (!['Strong Buy','Buy','Hold','Sell','Strong Sell'].includes(consensus) && !total) {
            return '<div class="si-no-ratings"><strong>Analyst ratings unavailable</strong><p>No analyst consensus was supplied. Missing ratings do not mean Hold or Neutral.</p></div>'+qualityNote(a.data_quality?.fields?.consensus || {freshness:'unavailable',reason:a.data_quality?.last_error || 'missing_coverage'});
        }

        const colors = {
            'Strong Buy':  { bg:'#dcfce7', border:'#86efac', text:'#15803d', dot:'#16a34a' },
            'Buy':         { bg:'#d1fae5', border:'#6ee7b7', text:'#047857', dot:'#10b981' },
            'Hold':        { bg:'#fef9c3', border:'#fde047', text:'#a16207', dot:'#eab308' },
            'Sell':        { bg:'#fee2e2', border:'#fca5a5', text:'#b91c1c', dot:'#ef4444' },
            'Strong Sell': { bg:'#fecdd3', border:'#fda4af', text:'#9f1239', dot:'#dc2626' },
            'N/A':         { bg:'#f1f5f9', border:'#cbd5e1', text:'#475569', dot:'#94a3b8' },
        };
        const c = colors[consensus] || colors['N/A'];

        const upside = (a.target_mean && current) ? ((a.target_mean - current) / current * 100) : null;
        const upsideStr = upside != null ? (upside >= 0 ? '+' : '') + upside.toFixed(1) + '%' : null;
        const upsideColor = upside != null ? (upside >= 0 ? '#16a34a' : '#dc2626') : '#64748b';

        // Score gauge: map consensus to 0–100
        const scoreMap = {'Strong Buy':88,'Buy':70,'Hold':50,'Sell':30,'Strong Sell':12,'N/A':50};
        const score = scoreMap[consensus] || 50;
        // Gauge arc: 180deg semicircle
        const gaugePct = score / 100;
        const gaugeColor = score >= 70 ? '#16a34a' : score >= 55 ? '#22c55e' : score <= 30 ? '#dc2626' : score <= 45 ? '#ef4444' : '#eab308';

        // Rating breakdown rows
        const ratingData = [
            { label: 'Strong Buy',  count: a.strong_buy  || 0, color: '#16a34a' },
            { label: 'Buy',         count: a.buy         || 0, color: '#22c55e' },
            { label: 'Hold',        count: a.hold        || 0, color: '#eab308' },
            { label: 'Sell',        count: a.sell        || 0, color: '#ef4444' },
            { label: 'Strong Sell', count: a.strong_sell || 0, color: '#dc2626' },
        ];

        const barsHtml = ratingData.map(r => {
            const pct = total > 0 ? (r.count / total * 100) : 0;
            return `<div class="si-reco-row">
                <span class="si-reco-label">${r.label}</span>
                <div class="si-reco-bar-wrap">
                    <div class="si-reco-bar" style="width:${pct.toFixed(0)}%;background:${r.color};"></div>
                </div>
                <span class="si-reco-count" style="color:${r.count > 0 ? r.color : '#cbd5e1'}">${r.count}</span>
            </div>`;
        }).join('');

        // Target price mini-cards
        const targetHtml = a.target_mean ? `
        <div class="si-target-strip">
            <div class="si-target-mini">
                <div class="si-target-mini-label">Low</div>
                <div class="si-target-mini-val">${sym}${fmt(a.target_low || 0)}</div>
            </div>
            <div class="si-target-mini si-target-mini-mean">
                <div class="si-target-mini-label">Mean Target</div>
                <div class="si-target-mini-val si-target-mini-val-lg">${sym}${fmt(a.target_mean)}</div>
                ${upsideStr ? `<div class="si-target-upside" style="color:${upsideColor}">${upsideStr} potential</div>` : ''}
            </div>
            <div class="si-target-mini">
                <div class="si-target-mini-label">High</div>
                <div class="si-target-mini-val">${sym}${fmt(a.target_high || 0)}</div>
            </div>
        </div>` : '';

        const srcLabel = a._source || a.data_quality?.fields?.consensus?.source || 'Yahoo Finance';
        const qNote = qualityNote(a.data_quality?.fields?.consensus);
        return `
        <!-- Consensus + Gauge row -->
        <div class="si-analyst-top">
            <!-- Left: Gauge -->
            <div class="si-gauge-wrap">
                <svg class="si-gauge-svg" viewBox="0 0 120 65" xmlns="http://www.w3.org/2000/svg">
                    <!-- Track -->
                    <path d="M10,60 A50,50 0 0,1 110,60" fill="none" stroke="#f1f5f9" stroke-width="12" stroke-linecap="round"/>
                    <!-- Fill — stroke-dasharray trick on semicircle path length ~157 -->
                    <path d="M10,60 A50,50 0 0,1 110,60" fill="none" stroke="${gaugeColor}" stroke-width="12"
                          stroke-linecap="round"
                          stroke-dasharray="${(gaugePct * 157).toFixed(1)} 157"
                          style="transition:stroke-dasharray 1s ease;"/>
                    <!-- Needle dot -->
                    <circle cx="60" cy="10" r="4" fill="${gaugeColor}" opacity="0.3"/>
                </svg>
                <div class="si-gauge-label">${newsEsc(consensus)}</div>
                <div class="si-gauge-sub">${analystCount > 0 ? analystCount + ' analysts' : total > 0 ? total + ' ratings' : newsEsc(srcLabel + ' data')}</div>
            </div>
            <!-- Right: Rating bars -->
            <div class="si-reco-section">
                ${total > 0 ? barsHtml : `<div class="si-no-ratings">
                    <i class="fas fa-info-circle"></i>
                    <span>Consensus based on ${newsEsc(srcLabel)} recommendation key. Detailed breakdown unavailable for this stock.</span>
                </div>`}
            </div>
        </div>

        <!-- Target prices -->
        ${targetHtml}

        <!-- Source note -->
        <div class="si-analyst-src">
            <i class="fas fa-circle-info"></i>
            ${newsEsc(srcLabel)} analyst data${qNote ? ' · ' + qNote : ''}
        </div>`;
    }

    // ── Chart ─────────────────────────────────────────────────────────────────
    function loadChart(symbol, tf) {
        const c = $id('si-chart-container');
        if (!c) return;
        c.innerHTML = '<div class="si-loading-sm"><i class="fas fa-spinner fa-spin"></i> Loading chart…</div>';

        fetch(`/si/candle?symbol=${encodeURIComponent(symbol)}&timeframe=${tf}`)
            .then(r => r.json())
            .then(data => {
                if (symbol !== _symbol || tf !== _currentTF || c !== $id('si-chart-container')) return;
                if (data.error || !data.candles?.length) {
                    c.innerHTML = '<div class="si-chart-empty">Chart data unavailable for this timeframe.</div>';
                    return;
                }
                buildChart(c, data.candles, tf);
                const note = $id('si-chart-quality');
                if (note) note.innerHTML = qualityNote(data.data_quality?.fields?.candles);
            })
            .catch(() => { if (symbol === _symbol && tf === _currentTF) c.innerHTML = '<div class="si-chart-empty">Failed to load chart.</div>'; });
    }

    function buildChart(container, candles, tf) {
        container.innerHTML = '';

        if (typeof LightweightCharts === 'undefined') {
            container.innerHTML = '<div class="si-chart-empty">Chart library not loaded. Please refresh.</div>';
            return;
        }

        try {
            const intraday = tf === '1D' || tf === '1W';
            // Filter out invalid/null/NaN candles
            const valid = (candles || []).filter(c => {
                if (!c || typeof c.time !== 'number') return false;
                const cl = Number(c.close);
                const op = Number(c.open);
                if (isNaN(cl) || !isFinite(cl)) return false;
                if (_chartType === 'candle' && (isNaN(op) || !isFinite(op))) return false;
                return true;
            });
            valid.sort((a,b) => a.time - b.time);

            // De-duplicate by time key
            const seen = new Set();
            const unique = valid.filter(c => {
                const k = intraday ? c.time : new Date(c.time*1000).toISOString().slice(0,10);
                return seen.has(k) ? false : seen.add(k);
            });

            if (unique.length === 0) {
                container.innerHTML = '<div class="si-chart-empty">No chart data available.</div>';
                return;
            }

            const toTime = c => intraday ? c.time : new Date(c.time*1000).toISOString().slice(0,10);

            if (_chart) { try { _chart.remove(); } catch(e){} _chart = null; }

            _chart = LightweightCharts.createChart(container, {
                width: container.clientWidth || 600,
                height: 320,
                layout: { background: { color: '#ffffff' }, textColor: '#475569' },
                grid: {
                    vertLines: { color: 'rgba(226,232,240,0.6)' },
                    horzLines: { color: 'rgba(226,232,240,0.6)' }
                },
                crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
                rightPriceScale: { borderColor: '#e2e8f0', scaleMargins:{ top:0.05, bottom:0.2 } },
                timeScale: {
                    borderColor: '#e2e8f0',
                    timeVisible: intraday,
                    secondsVisible: false,
                    fixLeftEdge: true,
                    fixRightEdge: true,
                },
                handleScale: { axisPressedMouseMove: true },
                handleScroll: { mouseWheel: true, pressedMouseMove: true },
            });

            // Determine if overall trend is up or down for area color
            const firstClose = unique[0].close;
            const lastClose  = unique[unique.length - 1].close;
            const trendUp    = lastClose >= firstClose;

            if (_chartType === 'area') {
                // ── Smooth area/line series ──────────────────────────────────
                const aData = unique.map(c => ({ time: toTime(c), value: c.close }));

                const areaColor  = trendUp ? 'rgba(34,197,94,0.15)' : 'rgba(239,68,68,0.1)';
                const lineColor  = trendUp ? '#16a34a' : '#dc2626';
                const topColor   = trendUp ? 'rgba(34,197,94,0.35)' : 'rgba(239,68,68,0.25)';
                const botColor   = 'rgba(255,255,255,0)';

                const as = _chart.addAreaSeries({
                    lineColor: lineColor,
                    topColor:  topColor,
                    bottomColor: botColor,
                    lineWidth: 2,
                    crosshairMarkerVisible: true,
                    crosshairMarkerRadius: 5,
                    crosshairMarkerBorderColor: lineColor,
                    crosshairMarkerBackgroundColor: '#ffffff',
                    priceLineVisible: true,
                    priceLineColor: lineColor,
                    priceLineWidth: 1,
                    priceLineStyle: LightweightCharts.LineStyle.Dashed,
                    lastValueVisible: true,
                });
                as.setData(aData);

            } else {
                // ── Candlestick series ───────────────────────────────────────
                const cData = unique.map(c => ({
                    time: toTime(c), open: c.open, high: c.high, low: c.low, close: c.close
                }));
                const cs = _chart.addCandlestickSeries({
                    upColor: '#22c55e', downColor: '#ef4444',
                    borderUpColor: '#16a34a', borderDownColor: '#dc2626',
                    wickUpColor: '#22c55e', wickDownColor: '#ef4444',
                });
                cs.setData(cData);
            }

            // ── Volume histogram (always shown at the bottom) ────────────────
            const vData = unique.map(c => ({
                time: toTime(c),
                value: (typeof c.volume === 'number' && !isNaN(c.volume) && isFinite(c.volume)) ? c.volume : 0,
                color: c.close >= c.open ? 'rgba(34,197,94,0.25)' : 'rgba(239,68,68,0.25)'
            }));
            const vs = _chart.addHistogramSeries({
                priceFormat: { type: 'volume' },
                priceScaleId: 'vol',
                scaleMargins: { top: 0.8, bottom: 0 }
            });
            vs.setData(vData);

            _chart.timeScale().fitContent();

            // Responsive resize (disconnect prior observer to avoid leaks across switches)
            if (_chartRO) { try { _chartRO.disconnect(); } catch(e){} _chartRO = null; }
            if (typeof ResizeObserver !== 'undefined') {
                _chartRO = new ResizeObserver(entries => {
                    if (_chart && entries[0]) _chart.applyOptions({ width: entries[0].contentRect.width });
                });
                _chartRO.observe(container);
            }

        } catch (err) {
            console.error('Chart build error:', err);
            container.innerHTML = `<div class="si-chart-empty">Chart error: ${err.message}</div>`;
        }
    }

    // ── News ──────────────────────────────────────────────────────────────────
    function loadNews(symbol) {
        const c = $id('si-news-container');
        if (!c) return;

        fetch(`/si/news?symbol=${encodeURIComponent(symbol)}`)
            .then(r => r.json())
            .then(data => {
                if (symbol !== _symbol || c !== $id('si-news-container')) return;
                const articles = (data.articles || []).filter(a => /^https?:\/\//i.test(a.url || ''));
                if (!articles.length) {
                    c.innerHTML = `<div class="si-news-empty">
                        <i class="fas fa-newspaper" style="font-size:1.5rem;color:#cbd5e1;margin-bottom:8px;"></i>
                        <p>${data.status === 'unavailable' || data.error ? 'News providers are temporarily unavailable. Please retry shortly.' : `No articles found in the past seven days for ${newsEsc(symbol)}.`}</p>
                    </div>`;
                    return;
                }
                c.innerHTML = articles.slice(0, 6).map(a => {
                    const dateStr = a.datetime
                        ? new Date(a.datetime * 1000).toLocaleDateString('en-IN', {day:'numeric',month:'short',year:'numeric'})
                        : '';
                    return `
                    <a href="${newsEsc(a.url)}" target="_blank" rel="noopener noreferrer" class="si-news-item">
                        <div class="si-news-title">${newsEsc(a.headline || 'Untitled')}</div>
                        <div class="si-news-meta">
                            ${a.source ? `<span class="si-news-source">${newsEsc(a.source)}</span>` : ''}
                            ${dateStr ? `<span>${dateStr}</span>` : ''}
                        </div>
                    </a>`;
                }).join('');
                c.insertAdjacentHTML('beforeend', `<p class="sii-small">Company-news search · ${newsEsc(data.provider || 'Yahoo Finance')} · updated ${newsEsc(data.fetched_at ? new Date(data.fetched_at).toLocaleString('en-IN') : 'recently')}. Headlines are context, not verified causes of price movements.</p>`);
            })
            .catch(err => {
                console.error('News fetch error:', err);
                c.innerHTML = '<div class="si-news-empty"><p>News temporarily unavailable.</p></div>';
            });
    }

    // ── Quote refresh ─────────────────────────────────────────────────────────
    function refreshQuote() {
        if (!_symbol) return;
        fetch(`/si/quote?symbol=${encodeURIComponent(_symbol)}`)
            .then(r => r.json())
            .then(q => {
                if (q.error) return;
                const priceEl = document.getElementById('si-price');
                const changeEl = document.getElementById('si-change');
                if (priceEl) {
                    const sym = q.currency === 'USD' ? '$' : '₹';
                    priceEl.textContent = sym + fmt(q.current);
                    priceEl.classList.add('si-flash');
                    setTimeout(() => priceEl.classList.remove('si-flash'), 700);
                }
                if (changeEl) {
                    const up = (q.change||0) >= 0;
                    changeEl.className = 'si-price-change ' + (up?'si-up':'si-down');
                    changeEl.innerHTML = `${up?'▲':'▼'} ${Math.abs(q.change||0).toFixed(2)} (${fmtPct(q.change_pct)})`;
                }
            }).catch(()=>{});
    }

    // ── Chart type toggle ─────────────────────────────────────────────────────
    function setChartType(type) {
        _chartType = type;
        document.querySelectorAll('.si-ct-btn').forEach(b => {
            b.classList.toggle('active', b.id === `si-ct-${type}`);
        });
        loadChart(_symbol, _currentTF);
    }

    // ── Timeframe ─────────────────────────────────────────────────────────────
    function changeTimeframe(tf) {
        _currentTF = tf;
        document.querySelectorAll('.si-tf-btn').forEach(b => b.classList.toggle('active', b.textContent===tf));
        loadChart(_symbol, tf);
    }

    // ── Error ─────────────────────────────────────────────────────────────────
    function showError(msg) {
        const d = $id('stock-dashboard');
        if (d) d.innerHTML = `
        <div class="si-error-card">
            <div style="font-size:2.5rem;margin-bottom:12px;">⚠️</div>
            <div class="si-error-title">Could not load stock data</div>
            <div class="si-error-msg">${msg}</div>
            <div class="si-error-hint">Try: RELIANCE · TCS · INFY · SUZLON · DELHIVERY · AAPL · MSFT</div>
        </div>`;
    }

    function stopAutoRefresh() {
        if (_refreshTimer) { clearInterval(_refreshTimer); _refreshTimer = null; }
        if (_chartRO) { try { _chartRO.disconnect(); } catch(e){} _chartRO = null; }
        if (_chart) { try { _chart.remove(); } catch(e){} _chart = null; }
    }

    // ── Dashboard search bar with autocomplete ────────────────────────────────
    document.addEventListener('DOMContentLoaded', () => {
        const btn  = document.getElementById('fh-search-btn');
        const inp  = document.getElementById('fh-search-input');
        const drop = document.getElementById('fh-search-dropdown');

        if (!inp) return;

        // Reuse fuzzyScore if defined in page scope, else use simple includes
        function _score(str, q) {
            str = str.toLowerCase(); q = q.toLowerCase().trim();
            if (!q) return 0;
            if (str === q) return 100;
            if (str.startsWith(q)) return 90;
            if (str.includes(q)) return 70;
            let si=0,qi=0,sc=0;
            while(si<str.length&&qi<q.length){if(str[si]===q[qi]){sc++;qi++;}si++;}
            return qi===q.length?Math.round(50*sc/q.length):0;
        }

        function showDrop(val) {
            if (!drop) return;
            if (!val || val.length < 1) { drop.style.display = 'none'; return; }

            const list = (typeof STOCK_MASTER_LIST !== 'undefined') ? STOCK_MASTER_LIST : [];
            const scored = list.map(s => ({
                s,
                score: Math.max(_score(s.v, val), _score(s.l, val))
            })).filter(x => x.score > 0).sort((a,b) => b.score - a.score).slice(0,12);

            if (!scored.length) {
                drop.innerHTML = `<div style="padding:10px 14px;font-size:12px;color:#64748b;font-style:italic;">
                    Press Enter to search "<strong>${val.toUpperCase()}</strong>"</div>`;
            } else {
                drop.innerHTML = scored.map(({s}) => {
                    const logoHtml = (typeof window.renderStockSquircle === 'function')
                        ? window.renderStockSquircle(s.v, s.l, '28px', '7px')
                        : '';
                    return `
                    <div class="fh-drop-item" data-ticker="${s.v}" style="
                        padding:9px 14px;cursor:pointer;display:flex;align-items:center;
                        gap:10px;border-bottom:1px solid #f1f5f9;
                        transition:background 0.12s;font-family:inherit;">
                        ${logoHtml}
                        <div style="flex:1;min-width:0;display:flex;align-items:center;justify-content:space-between;gap:8px;">
                            <span style="font-size:12.5px;font-weight:600;color:#0f172a;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${s.l}</span>
                            <span style="font-size:11px;font-weight:700;color:#2563eb;background:#eff6ff;
                                padding:2px 8px;border-radius:20px;white-space:nowrap;">${s.v}</span>
                        </div>
                    </div>`;
                }).join('');
            }
            drop.style.display = 'block';
        }

        inp.addEventListener('input', () => showDrop(inp.value.trim()));
        inp.addEventListener('focus', () => { if(inp.value.trim()) showDrop(inp.value.trim()); });

        // Click on dropdown item
        if (drop) {
            drop.addEventListener('mousedown', e => {
                const item = e.target.closest('.fh-drop-item');
                if (item) {
                    e.preventDefault();
                    const ticker = item.dataset.ticker;
                    inp.value = ticker;
                    drop.style.display = 'none';
                    load(ticker);
                }
            });
            // Hover highlight
            drop.addEventListener('mouseover', e => {
                const item = e.target.closest('.fh-drop-item');
                if (item) item.style.background = '#f8fafc';
            });
            drop.addEventListener('mouseout', e => {
                const item = e.target.closest('.fh-drop-item');
                if (item) item.style.background = '';
            });
        }

        // Enter / button submit
        function doSearch() {
            const v = inp.value.trim();
            if (!v) return;
            if (drop) drop.style.display = 'none';
            load(v);
        }

        if (btn) btn.addEventListener('click', doSearch);
        inp.addEventListener('keydown', e => {
            if (e.key === 'Enter') { doSearch(); }
            if (e.key === 'Escape' && drop) drop.style.display = 'none';
        });

        // Close dropdown on outside click
        document.addEventListener('click', e => {
            if (drop && !inp.contains(e.target) && !drop.contains(e.target)) {
                drop.style.display = 'none';
            }
        });
    });

    return { load, changeTimeframe, setChartType, stopAutoRefresh, refresh: () => { if (_symbol) load(_symbol); } };
})();
