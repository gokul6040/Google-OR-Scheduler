/* Shared drawer/Operations components for test and explicitly enabled main workflows. */
window.therapyWhatsapp = (() => {
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#039;'}[c]));
  const preview = data => data.mode.startsWith('PREVIEW');
  const label = value => String(value || 'Not reported').toLowerCase().replaceAll('_', ' ').replace(/\b\w/g, c => c.toUpperCase());
  const action = (title, kind, attrs = '', disabled = false) => `<button type="button" class="secondary-button compact-button" data-wa-action="${kind}" ${attrs} ${disabled ? 'disabled' : ''}>${esc(title)}</button>`;
  const table = (headers, rows, extraClass = '') => `<div class="wa-table ${esc(extraClass)}"><table class="data-table"><thead><tr>${headers.map(h => `<th>${esc(h)}</th>`).join('')}</tr></thead><tbody>${rows.length ? rows.map(row => `<tr>${row.map(cell => `<td>${cell}</td>`).join('')}</tr>`).join('') : `<tr><td colspan="${headers.length}">Nothing yet.</td></tr>`}</tbody></table></div>`;
  const post = (api, path, body) => api(path, {method:'POST', body:JSON.stringify(body)});
  const readiness = (data, patient) => data.messaging_paused ? 'Messaging is OFF — offers remain queued' : preview(data) && data.test_data ? 'Preview — no messages sent' : data.workspace === 'main' && !data.recipients[patient] ? 'Import a verified parent number before publishing' : preview(data) ? 'Preview — no messages sent' : !data.recipients[patient] ? 'Recipient not configured' : data.message_mode === 'session' && !data.windows[patient]?.open ? `${data.recipients[patient]} · offer will wait for a parent message` : `${data.recipients[patient]} · ready to receive`;
  const ready = (data, patient) => (preview(data) && (data.test_data || data.workspace !== 'main')) || Boolean(data.recipients[patient]);

  function messageBody(offer, data, scope) {
    const sent = offer.send_status === 'SENT' && !preview(data);
    const saved = sent && offer.accepted_body;
    const title = saved ? (offer.accepted_format === 'template' ? 'Sent template · rendered copy' : 'Sent message')
      : sent ? 'Message preview · original text not saved' : preview(data) ? 'Message preview · not sent' : 'Message preview';
    const time = sent && offer.accepted_at ? `<small>Accepted ${esc(stamp(offer.accepted_at))} IST</small>` : '';
    const text = saved || offer.message_preview;
    const formatted = esc(text).replace(/\*([^*\n]+)\*/g, '<b>$1</b>');
    const body = text ? `<pre dir="auto">${formatted}</pre>` : '<p>Message text unavailable.</p>';
    return scope === 'reply'
      ? `<section class="wi-message"><strong>${title}</strong>${time}${body}</section>`
      : `<details><summary>${title}</summary>${time}${body}</details>`;
  }

  function offerCard(offer, data, scope) {
    const fieldId = `wa-reply-${scope}-${offer.token}`;
    const reply = {YES:'Yes — visit confirmed', NO:offer.state === 'DECLINED' ? 'Unavailable for the whole day' : 'Cannot attend received — booking still reserved; staff review', VISIT:'Cannot attend this visit', DAY:'Unavailable that day', HELP:'Help requested — see inbox', RESCHEDULE:'Reschedule requested — see inbox'}[offer.last_reply] || (offer.assumed_accepted ? 'Assumed accepted at staff cutoff — no parent reply' : ({UNKNOWN:'Delivery unknown — staff review',UNSUBSCRIBED:'Parent unsubscribed — not sent; contact another way',NEEDS_ATTENTION:'Needs staff follow-up',BLOCKED:'Sending paused — configuration review',RETRY_WAIT:'Temporary rejection — retry scheduled'}[offer.send_status] || (['QUEUED','WAITING_FOR_CONTACT','WAITING_FOR_SYNC','WAITING_FOR_ENABLE','PROCESSING'].includes(offer.send_status) ? 'Offer not sent yet' : 'Awaiting parent reply')));
    const deadline = offer.expires_at ? `Reply deadline: ${new Date(offer.expires_at).toLocaleString('en-IN',{timeZone:'Asia/Kolkata'})} IST` : offer.state === 'PENDING' ? 'The reply window starts when this offer is sent.' : '';
    const simulate = preview(data) && (data.allow_simulation || data.workspace !== 'main') && ['PENDING','CONFIRMED'].includes(offer.state)
      ? `<div class="wa-preview-reply"><div class="wa-reply-field"><label for="${esc(fieldId)}">Preview reply for ${esc(offer.patient)}</label><select id="${esc(fieldId)}" data-wa-reply="${esc(offer.token)}">${[['YES','Yes'],['NO','Cannot attend — whole day'],['HELP','Help'],['DAY','Unavailable that day'],['RESCHEDULE','Request reschedule']].map(([value,title]) => `<option value="${value}">${title}</option>`).join('')}</select></div>${action('Simulate reply','simulate',`data-token="${esc(offer.token)}"`)}</div>` : '';
    return `<article class="wa-offer">${messageBody(offer,data,scope)}<div class="wa-offer-heading"><strong>${esc(offer.patient)}</strong><span class="soft-pill">${esc(label(offer.state))}</span></div><dl class="wa-status-grid"><div><dt>Sending</dt><dd>${esc(label(offer.send_status))}</dd></div><div><dt>Delivery receipt</dt><dd>${esc(preview(data) ? 'Preview only' : label(offer.delivery))}</dd></div><div><dt>Parent reply</dt><dd>${esc(reply)}</dd></div></dl>${offer.send_error ? `<p class="${offer.send_status === 'WAITING_FOR_CONTACT' ? 'fine-print' : 'wa-error'}">${esc(offer.send_error)}</p>` : ''}${deadline ? `<p class="fine-print">${esc(deadline)}</p>` : ''}<small class="wa-reference">Reference: ${esc(offer.token)}</small>${simulate}</article>`;
  }

  function appointmentActions(item, data) {
    if (item.status === 'PROPOSED') return `${action(preview(data) ? 'Publish preview offer' : 'Publish WhatsApp offer','publish',`data-id="${item.id}"`,!ready(data,item.patient))}<small>${esc(readiness(data,item.patient))}</small>`;
    if (item.status === 'CONFIRMED') return `<div class="wa-actions">${action('Completed','attendance',`data-id="${item.id}" data-status="COMPLETED"`)}${action('No-show','attendance',`data-id="${item.id}" data-status="NO_SHOW"`)}</div>`;
    return `<span>${esc(['COMPLETED','NO_SHOW'].includes(item.status) ? label(item.status) : 'Attendance available after confirmation')}</span>`;
  }

  function controller(body, options, render, active, getDate, notice) {
    let data = null, busy = false, timer = null, signature = '';
    const valid = () => body.isConnected && active();
    function paint(next) {
      const focus = body.contains(document.activeElement) ? document.activeElement : null;
      const filter = focus?.dataset.waFilter;
      const selection = filter && focus.tagName === 'INPUT' ? [focus.selectionStart, focus.selectionEnd] : null;
      const selections = new Map([...body.querySelectorAll('[data-wa-reply]')].map(el => [el.dataset.waReply,el.value]));
      const expanded = new Set([...body.querySelectorAll('details[data-wa-detail][open]')].map(el => el.dataset.waDetail));
      body.innerHTML = render(next);
      body.querySelectorAll('details[data-wa-detail]').forEach(el => { el.open = expanded.has(el.dataset.waDetail); });
      body.querySelectorAll('[data-wa-reply]').forEach(el => { if (selections.has(el.dataset.waReply)) el.value = selections.get(el.dataset.waReply); });
      if (filter) {
        const field = [...body.querySelectorAll('[data-wa-filter]')].find(el => el.dataset.waFilter === filter);
        field?.focus();
        if (selection) field?.setSelectionRange(...selection);
      }
    }
    async function refresh(force = false) {
      if (!valid()) return;
      try {
        const requested = getDate();
        const next = await options.api(`/api/state?date=${encodeURIComponent(requested)}`);
        if (!valid() || requested !== getDate()) return;
        const previousAppointments = data && JSON.stringify(data.appointments);
        data = next;
        const serialized = JSON.stringify(next);
        const editing = body.contains(document.activeElement) && document.activeElement.matches('input,select,textarea');
        if (force || (signature !== serialized && !editing)) {
          paint(next);
          signature = serialized;
        }
        if (!busy && previousAppointments && previousAppointments !== JSON.stringify(next.appointments)) await options.onChanged();
      } catch (error) { if (valid()) notice(error.message, true); }
    }
    async function mutate(button) {
      if (busy || !data) return;
      const kind = button.dataset.waAction;
      busy = true;
      body.querySelectorAll('button').forEach(el => el.disabled = true);
      try {
        let result;
        if (kind === 'publish') result = await post(options.api,'/api/publish',{date:getDate(), ...(button.dataset.id ? {appointment_id:Number(button.dataset.id)} : {})});
        if (kind === 'simulate') {
          const selected = [...body.querySelectorAll('[data-wa-reply]')].find(el => el.dataset.waReply === button.dataset.token);
          result = await post(options.api,'/api/simulate',{token:button.dataset.token,action:selected.value});
        }
        if (kind === 'attendance') result = await post(options.api,'/api/attendance',{id:Number(button.dataset.id),status:button.dataset.status});
        if (kind === 'resume-sending') result = await post(options.api,'/api/resume-sending',{});
        if (kind === 'resolve') result = await post(options.api,'/api/resolve',{id:Number(button.dataset.id)});
        if (kind === 'process-inbound') result = await post(options.api,'/api/process',{});
        if (preview(data)) await post(options.api,'/api/process',{});
        await refresh(true);
        if (valid()) notice(kind === 'resolve' ? 'Request marked as resolved.' : kind === 'publish' ? `${result.offers} visit offer(s) ${preview(data) ? 'published in preview. No messages sent.' : 'queued for WhatsApp.'}` : 'Saved. Replies, attendance and weekly progress are updated.');
        if (kind !== 'resolve') await options.onChanged();
      } catch (error) { if (valid()) notice(error.message, true); }
      finally {
        busy = false;
        if (valid()) { signature = ''; await refresh(true); }
      }
    }
    body.addEventListener('click', event => {
      const button = event.target.closest('[data-wa-action]');
      if (button && body.contains(button)) mutate(button);
    });
    function poll() {
      timer = setTimeout(async () => {
        if (!valid()) return;
        if (!busy) await refresh();
        if (valid()) poll();
      }, 5000);
    }
    refresh(true).then(poll);
    return {refresh:() => !busy && refresh(true), redraw:() => { if (data && !busy) paint(data); }, stop:() => clearTimeout(timer)};
  }

  let drawerController = null, operationsController = null, operationsDate = null;

  function mountAppointment(options) {
    drawerController?.stop();
    const {root,item} = options;
    root.innerHTML = '<h3>WhatsApp & attendance</h3><p class="wa-notice" role="status"></p><div class="wa-body">Loading visit status…</div>';
    const notice = (message,error=false) => { const el = root.querySelector('.wa-notice'); el.textContent = message; el.classList.toggle('wa-error',error); };
    drawerController = controller(root.querySelector('.wa-body'),options,data => {
      const appointment = data.appointments.find(a => a.id === item.id);
      if (!appointment) return '<p>Appointment is no longer on this date. Refresh the calendar.</p>';
      const offers = data.offers.filter(o => o.appointment_ids.includes(item.id));
      return `<p class="wa-mode">${esc(data.mode)}</p><p class="wa-explanation">${esc(readiness(data,appointment.patient))}. Publishing offers the child’s complete continuous visit.</p><div class="wa-drawer-actions">${appointmentActions(appointment,data)}</div>${offers.map(o => offerCard(o,data,'appointment')).join('') || '<p class="fine-print">No WhatsApp offer has been published for this visit.</p>'}`;
    }, () => Boolean(root.closest('.drawer.open')), () => item.date, notice);
  }

  const shiftDay = (day, amount) => {
    const date = new Date(day + 'T12:00:00Z');
    date.setUTCDate(date.getUTCDate() + amount);
    return date.toISOString().slice(0,10);
  };
  const todayIST = () => new Date(Date.now() + 330 * 60000).toISOString().slice(0,10);
  const stamp = value => value ? new Date(value).toLocaleString('en-IN',
    {timeZone:'Asia/Kolkata',day:'numeric',month:'short',hour:'numeric',minute:'2-digit'}) : '—';

  function operationsBody(data, patients, view) {
    const names = new Map(patients.map(p => [p.code, p.name]));
    const offers = new Map(data.offers.map(o => [o.token,o]));
    const appointments = new Map(data.appointments.map(a => [a.id,a]));
    const problem = o => !['CLOSED','DECLINED'].includes(o.state) &&
      (['FAILED','UNKNOWN','NEEDS_ATTENTION','BLOCKED','WAITING_FOR_CONTACT'].includes(o.send_status) || o.delivery === 'failed');
    const delivery = o => ({WAITING_FOR_CONTACT:'Parent must message first', UNKNOWN:'Delivery unknown',
      NEEDS_ATTENTION:'Sending needs review', BLOCKED:'Sending blocked'}[o.send_status] || 'Delivery failed');
    const replyLabel = o => {
      if (o.last_reply === 'YES') return 'Yes';
      if (['NO','VISIT','DAY'].includes(o.last_reply)) return 'No';
      if (o.last_reply === 'HELP') return 'Help requested';
      if (o.last_reply === 'RESCHEDULE') return 'Reschedule requested';
      if (o.state === 'DECLINED') return 'Declined';
      if (o.assumed_accepted && o.state === 'CONFIRMED') return 'Confirmed without a reply';
      if (o.state === 'CLOSED') return 'Offer withdrawn';
      if (o.state === 'EXPIRED') return 'No reply before deadline';
      if (['FAILED','BLOCKED','NEEDS_ATTENTION','UNSUBSCRIBED'].includes(o.send_status) || o.delivery === 'failed') return 'Not delivered';
      if (o.send_status === 'UNKNOWN') return 'Delivery unknown';
      if (o.send_status !== 'SENT' && !(preview(data) && o.send_status === 'SIMULATED')) return 'Not sent yet';
      return 'Awaiting reply';
    };

    const queues = {action:[], visits:[], other:[], resolved:[]};
    const flagged = new Set();
    for (const item of data.inbox) {
      const offer = offers.get(item.offer_token);
      const status = /requested help/i.test(item.reason) ? 'Help requested'
        : /requested reschedule/i.test(item.reason) ? 'Change requested'
        : /whatsapp/i.test(item.reason) && offer && problem(offer) ? delivery(offer) : item.reason;
      const key = item.resolved ? 'resolved' : (offer || item.visit_date === operationsDate) ? 'action' : 'other';
      queues[key].push({id:'i'+item.id, code:item.patient, item, offer, status, at:item.created_at});
      if (key === 'action' && /whatsapp|delivery/i.test(item.reason)) flagged.add(offer.token);
    }
    for (const offer of [...data.offers].reverse()) {
      const row = {id:'o'+offer.token, code:offer.patient, offer, at:offer.replied_at, status:replyLabel(offer)};
      queues.visits.push(row);
      if (problem(offer) && !offer.delivery_reviewed && !flagged.has(offer.token)) queues.action.push({...row,status:delivery(offer)});
    }
    for (const [index, family] of (data.unsubscribed || []).entries()) {
      queues.other.push({id:'u'+index, code:(family.patients || []).join(', '), family, status:'Unsubscribed', at:family.since});
    }
    const tabs = {action:'Needs action',visits:'Visits & replies',other:'Other dates & undated',resolved:'Resolved'};
    const rows = queues[view.tab];
    const statuses = [...new Set(rows.map(row => row.status))].sort();
    if (!statuses.includes(view.status)) view.status = '';
    const name = row => row.family ? (row.family.patients || []).map(code => names.get(code) || code).join(', ') || row.family.phone
      : names.get(row.code) || row.code || 'Unmatched message';
    const matches = rows.filter(row => (!view.status || row.status === view.status) &&
      (name(row)+' '+(row.code || '')).toLowerCase().includes(view.query.trim().toLowerCase()));
    const size = 12;
    const pages = Math.max(1,Math.ceil(matches.length/size));
    view.page = Math.min(pages,view.page);
    const page = matches.slice((view.page-1)*size,view.page*size);
    const current = page.find(row => row.id === view.selected) || page[0];
    view.selected = current?.id;
    const visits = row => row.item?.visit_date === operationsDate && row.code
      ? data.appointments.filter(a => a.patient === row.code && a.date === operationsDate &&
          ['PROPOSED','PENDING_CONFIRMATION','CONFIRMED'].includes(a.status))
      : (row.offer?.appointment_ids || []).map(id => appointments.get(id)).filter(Boolean);
    const list = page.map(row => {
      const items = visits(row);
      const tone = /failed|blocked|unknown|declined|^No$/i.test(row.status) ? 'bad' : row.status === 'Yes' ? 'good'
        : row.status === 'Help requested' ? 'help' : row.status === 'Change requested' ? 'change' : '';
      return `<button type="button" class="wi-row" data-pick="${esc(row.id)}" aria-pressed="${!view.closed && row === current}">
        <span><strong>${esc(name(row))}</strong><small>${esc(row.code)}</small></span>
        <span>${esc(items.map(a=>a.time).join(', ') || row.item?.visit_date || '—')}<small>${esc([...new Set(items.map(a=>a.therapy))].join(', '))}</small></span>
        <span class="${tone}">${esc(row.status)}</span><span>${esc(stamp(row.at))}</span></button>`;
    }).join('');
    function details(row) {
      const {item,offer,family,status} = row;
      const step = view.tab === 'visits' ? '' : family ? 'Contact this family another way.'
        : status === 'Help requested' ? 'Call the parent to find out what they need. Their booking stays unchanged.'
        : status === 'Change requested' ? 'Agree on a new time with the parent before changing the booking.'
        : offer && problem(offer) ? 'Check delivery and contact the parent another way if needed.' : '';
      return `<aside class="wi-detail" aria-label="Follow-up details">
        <div>Follow-up details<button type="button" data-close-detail aria-label="Close details">×</button></div>
        <h3>${esc(name(row))}</h3>${esc(row.code)} ${esc(family?.phone)}
        ${visits(row).map(a=>`<section><strong>${esc(a.date)} · ${esc(a.time)}</strong><br>${esc(a.therapy)} with ${esc(a.therapist)}<br>${esc(label(a.status))}</section>`).join('')}
        ${step && !item?.resolved ? `<section><strong>Next step</strong><p>${esc(step)}</p></section>`:''}
        ${item ? `<section><strong>${item.resolved?'Resolved · ':''}${esc(item.reason)}</strong><p>${esc(item.text)}</p>
          ${item.resolved ? '' : action(item.retry_on_resolve?'Resolve & queue retry':'Mark resolved','resolve',`data-id="${item.id}"`)}</section>` : ''}
        ${offer ? `<details class="wa-detail wi-message-details" data-wa-detail="offer-${esc(offer.token)}"><summary>Message & delivery details</summary>${offerCard(offer,data,'reply')}</details>`:''}
      </aside>`;
    }
    const hint = {other:'Open requests outside this date, unmatched messages and unsubscribed families.',resolved:'Latest 100 resolved requests across all dates.'}[view.tab];
    return `<div class="wi-tabs">${Object.entries(tabs).map(([key,title])=>`<button type="button" data-queue="${key}" aria-pressed="${key===view.tab}">${title} <span>${queues[key].length}</span></button>`).join('')}</div>
      <div class="wi-tools">
        <div><button type="button" data-day="-1" aria-label="Previous day">‹</button><input aria-label="Appointment date" type="date" class="wa-date" value="${esc(operationsDate)}"><button type="button" data-day="1" aria-label="Next day">›</button></div>
        <div>${['Today','Tomorrow'].map((title,i)=>`<button type="button" data-jump="${i}" aria-pressed="${operationsDate===shiftDay(todayIST(),i)}">${title}</button>`).join('')}</div>
        <input type="search" data-wa-filter="query" aria-label="Patient name or ID" placeholder="Patient name or ID" value="${esc(view.query)}">
        <select data-wa-filter="status" aria-label="Status"><option value="">All statuses</option>${statuses.map(s=>`<option ${view.status===s?'selected':''}>${esc(s)}</option>`).join('')}</select>
      </div>
      ${hint?`<p class="fine-print">${hint}</p>`:''}
      ${data.sending_paused?'<p class="wa-error">Sending paused. Check the connection in message history.</p>':''}
      ${list ? `<div class="wi-grid ${view.explicit?'wi-open':''}"><div class="wi-list">
        <div class="wi-row"><span>Patient</span><span>Appointment</span><span>Status</span><span>${view.tab==='visits'?'Replied':'Reported'} · IST</span></div>
        ${list}<footer>${page.length} of ${matches.length} shown ${pages>1?`· Page ${view.page} of ${pages}
          <button data-page="${view.page-1}" ${view.page===1?'disabled':''}>Previous</button>
          <button data-page="${view.page+1}" ${view.page===pages?'disabled':''}>Next</button>`:''}</footer></div>
        ${view.closed?'':details(current)}</div>` : `<p class="wi-empty">${rows.length?'No matches. Try another name or status.':({action:'No requests for this date. Check Other dates & undated for remaining follow-ups.',visits:'No WhatsApp offers for this date.',other:'No other follow-ups.',resolved:'No resolved requests.'})[view.tab]}</p>`}
      <details class="wa-detail wa-followup-details" data-wa-detail="history"><summary>Message history</summary>${table(['Type','Status','Delivery / issue'],data.jobs.map(j => [esc(label(j.kind)),esc(label(j.status)),esc(j.error || j.delivery || 'Not reported')]))}${data.messaging_paused ? action('Process received replies','process-inbound') : ''}${data.sending_paused ? action('Resume after configuration fix','resume-sending') : ''}</details>`;
  }

  function mountOperations(options) {
    operationsController?.stop();
    operationsDate ||= shiftDay(todayIST(),1);
    const view = {tab:'action', page:1, status:'', query:''};
    const panel = document.createElement('section');
    panel.className = 'panel wa-panel wi-panel';
    panel.innerHTML = `<div class="panel-header">
      <h2>WhatsApp inbox</h2><span class="wi-mode"></span>
      <button type="button" class="secondary-button compact-button" data-wa-refresh>Refresh</button>
      <button type="button" class="secondary-button compact-button" aria-expanded="false" data-settings>Settings</button>
      </div><div class="panel-body"><div class="wi-settings" hidden><div class="wa-school-switch"></div></div>
      <p class="wa-notice" role="status"></p><div class="wa-body">Loading replies…</div></div>`;
    options.root.querySelector('#operations-panel-whatsapp').append(panel);
    const settings = panel.querySelector('.wi-settings');
    panel.querySelector('[data-settings]').onclick = event => {
      settings.hidden = !settings.hidden;
      event.currentTarget.setAttribute('aria-expanded',String(!settings.hidden));
    };
    const notice = (message,error=false) => { const el = panel.querySelector('.wa-notice'); el.textContent = message; el.classList.toggle('wa-error',error); };
    const school = panel.querySelector('.wa-school-switch');
    const paintSchool = data => {
      const state = data.school_messaging;
      if (!state) { school.innerHTML = ''; return; }
      const count = `${state.children} school ${state.children === 1 ? 'child' : 'children'}`;
      school.innerHTML = `<span class="soft-pill ${state.on ? 'wa-school-on' : 'wa-school-off'}">School messaging ${state.on ? 'ON' : 'OFF'} · ${count}</span><button type="button" class="secondary-button compact-button" data-wa-school="${state.on ? 'off' : 'on'}">${state.on ? 'Deactivate messaging for School' : 'Activate messaging for School'}</button>`;
    };
    school.addEventListener('click', async event => {
      const button = event.target.closest('[data-wa-school]');
      if (!button || button.disabled) return;
      const on = button.dataset.waSchool === 'on';
      const question = on
        ? 'Turn WhatsApp messaging ON for children with (S) or School in their name? It starts from the next night plan.'
        : 'Turn WhatsApp messaging OFF for children with (S) or School in their name? Their visits will go to Zoho as Scheduled without a message.';
      if (!window.confirm(question)) return;
      button.disabled = true;
      try {
        await post(options.api,'/api/school-messaging',{on});
        notice(on ? 'School messaging is ON from the next night plan.' : 'School messaging is OFF.');
        await operationsController.refresh(true);
      } catch (error) { notice(error.message, true); button.disabled = false; }
    });
    const body = panel.querySelector('.wa-body');
    operationsController = controller(body,options,data => {
      paintSchool(data);
      panel.querySelector('.wi-mode').textContent = preview(data) ? 'Preview · Sending off'
        : data.messaging_paused || data.sending_paused ? 'Sending paused' : '';
      return operationsBody(data,options.patients,view);
    },() => options.root.classList.contains('active'),() => operationsDate,notice);
    const reset = () => Object.assign(view,{page:1,selected:null,explicit:false,closed:false});
    function changeDate(day) {
      if (!day || day === operationsDate) return operationsController.redraw();
      operationsDate = day;
      reset();
      view.status = '';
      notice('');
      body.innerHTML = 'Loading replies…';
      operationsController.refresh();
    }
    body.addEventListener('click', event => {
      const disclosure = event.target.closest('.wi-message-details > summary');
      if (disclosure) {
        requestAnimationFrame(() => {
          if (disclosure.parentElement?.open) disclosure.scrollIntoView({block:'start'});
        });
        return;
      }
      const btn = event.target.closest('button');
      if (!btn || btn.disabled || btn.hasAttribute('data-wa-action')) return;
      const d = btn.dataset;
      if (d.day) return changeDate(shiftDay(operationsDate,Number(d.day)));
      if (d.jump) return changeDate(shiftDay(todayIST(),Number(d.jump)));
      if (d.queue) {
        reset();
        view.tab = d.queue;
        view.status = '';
        notice('');
      } else if (d.page) {
        reset();
        view.page = Number(d.page);
      } else if (d.pick) Object.assign(view,{selected:d.pick,explicit:true,closed:false});
      else if ('closeDetail' in d) Object.assign(view,{closed:true,explicit:false});
      else return;
      operationsController.redraw();
      if (d.pick) {
        body.querySelector('[data-close-detail]')?.focus({preventScroll:true});
        body.querySelector('.wi-detail')?.scrollIntoView({block:'nearest'});
      }
      if ('closeDetail' in d) body.querySelector('[data-pick="'+CSS.escape(view.selected)+'"]')?.focus();
    });
    body.addEventListener('input', event => {
      if (event.target.dataset.waFilter !== 'query' || event.isComposing) return;
      reset();
      view.query = event.target.value;
      operationsController.redraw();
    });
    body.addEventListener('change', event => {
      if (event.target.matches('.wa-date')) return changeDate(event.target.value);
      if (event.target.dataset.waFilter !== 'status') return;
      reset();
      view.status = event.target.value;
      operationsController.redraw();
    });
    panel.querySelector('[data-wa-refresh]').onclick = () => operationsController.refresh();
    mountTherapyNames(settings, options, notice);
  }

  function mountTherapyNames(parent, options, notice) {
    const box = document.createElement('details');
    box.className = 'wa-detail wa-names';
    box.innerHTML = '<summary>Malayalam therapy names</summary><div data-wa-names>Loading…</div>';
    parent.append(box);
    const body = box.querySelector('[data-wa-names]');
    let data = null;
    const paint = () => {
      const missing = data.therapies.some(item => item.missing);
      body.innerHTML = `<p class="fine-print">Each name is converted once and used in every message. New therapies are converted automatically at 2 AM. You can correct a name here.</p>
        ${missing ? `<button type="button" class="secondary-button compact-button" data-wa-convert ${data.aiAvailable ? '' : 'disabled'}>Convert missing names now</button>${data.aiAvailable ? '' : '<small>AI is not set up here. Type the name instead.</small>'}` : ''}
        <ul class="wa-names-list">${data.therapies.map((item, index) => `<li><div><strong>${esc(item.name)}</strong><small class="${item.missing ? 'is-missing' : ''}">${item.missing ? 'Shown in English for now' : 'In use'}</small></div>
          <input type="text" lang="ml" maxlength="80" value="${esc(item.malayalam)}" aria-label="Malayalam name for ${esc(item.name)}" data-wa-name="${index}">
          <button type="button" class="secondary-button compact-button" data-wa-save-name="${index}">Save</button></li>`).join('')}</ul>`;
    };
    const run = async (work, done) => {
      body.querySelectorAll('button').forEach(button => { button.disabled = true; });
      try { data = await work(); notice(done(data)); paint(); }
      catch (error) { notice(error.message, true); body.querySelectorAll('button').forEach(button => { button.disabled = false; }); }
    };
    box.addEventListener('toggle', async () => {
      if (!box.open || data) return;
      try { data = await options.api('/api/therapy-names'); paint(); }
      catch (error) { body.textContent = error.message; }
    });
    body.addEventListener('click', event => {
      if (event.target.closest('[data-wa-convert]')) {
        run(() => post(options.api,'/api/therapy-names/convert',{}), result => result.converted.length ? `${result.converted.length} name(s) converted and in use.` : 'No name could be converted. Type it instead.');
        return;
      }
      const button = event.target.closest('[data-wa-save-name]');
      if (!button) return;
      const item = data.therapies[Number(button.dataset.waSaveName)];
      const malayalam = body.querySelector(`[data-wa-name="${button.dataset.waSaveName}"]`).value;
      run(() => post(options.api,'/api/therapy-names',{name:item.name,malayalam}), () => `Saved. New messages use this name for ${item.name}.`);
    });
  }

  function mountCalendar(options) {
    // Offers and Zoho exports are handled by the scheduled jobs.
    options.root.querySelectorAll('[data-wa-open], [data-zoho-open]').forEach(button => button.remove());
  }

  function openZohoExport(options, opener) {
    if (document.querySelector('.zoho-export-dialog')) return;
    // Capture the selected day. Calendar filters and unsaved previews do not
    // change the saved appointments exported by the server.
    const date = options.date;
    const day = new Date(`${date}T12:00:00+05:30`).toLocaleDateString('en-IN', {day:'numeric',month:'long',year:'numeric',timeZone:'Asia/Kolkata'});
    const dialog = document.createElement('dialog');
    dialog.className = 'test-workspace-login zoho-export-dialog';
    dialog.setAttribute('aria-labelledby','zohoExportTitle');
    dialog.innerHTML = `<h2 id="zohoExportTitle">Push to Zoho</h2><p><strong>${esc(day)}</strong> · Saved appointments for this date, across all calendar filters. Unsaved previews are excluded.</p><div data-zoho-summary aria-live="polite">Loading export preview…</div><p data-zoho-notice role="status"></p><div class="wa-actions"><button type="button" class="secondary-button" data-zoho-close>Cancel</button><button type="button" class="primary-button" data-zoho-confirm disabled>Push to Zoho</button></div>`;
    document.body.append(dialog);
    const summary = dialog.querySelector('[data-zoho-summary]');
    const notice = dialog.querySelector('[data-zoho-notice]');
    const confirm = dialog.querySelector('[data-zoho-confirm]');
    const close = dialog.querySelector('[data-zoho-close]');
    let busy = false;
    const message = (text, error=false) => { notice.textContent = text; notice.classList.toggle('wa-error',error); };
    close.onclick = () => dialog.close();
    dialog.addEventListener('cancel', event => { if (busy) event.preventDefault(); });
    dialog.addEventListener('close', () => { dialog.remove(); opener.focus(); });
    dialog.showModal();

    async function refreshPreview(showEmpty = true) {
      try {
        const result = await post(options.api,'/api/zoho/export/preview',{date});
        if (!dialog.isConnected) return;
        const last = result.lastPush?.completedAtIST;
        const batch = result.openBatch;
        const blocked = result.blockedReasons || [];
        const wrongDate = batch && batch.date !== date;
        summary.innerHTML = `${result.wouldAssumeAcceptedVisits ? `<p><strong>${result.wouldAssumeAcceptedVisits} sent visits</strong> have no reply. Pushing accepts these visits and includes their therapy appointments.</p>` : ''}${result.changes.length ? `<p><strong>${result.changes.length} appointment changes</strong> are ready to send.</p>` : !result.wouldAssumeAcceptedVisits && !batch ? '<p>No new appointment changes are ready.</p>' : ''}<p>Help requests and offers that were not sent stay for staff review. Existing Zoho rows are updated; repeat pushes do not create duplicates.</p>${batch ? `<p>An unfinished push for ${esc(batch.date)} ${wrongDate ? 'must be retried from that calendar date first' : 'will resume first'}.</p>` : ''}<p class="fine-print">Destination: ${esc(result.target)}${last ? `<br>Last successful push: ${esc(new Date(last).toLocaleString('en-IN',{timeZone:'Asia/Kolkata'}))} IST` : '<br>No successful push yet.'}</p>`;
        if (blocked.length) {
          summary.insertAdjacentHTML('beforeend', `<p><strong>${blocked.length} ${blocked.length === 1 ? 'appointment needs' : 'appointments need'} correction before this push.</strong></p><ul>${blocked.slice(0,10).map(row => `<li>${esc(row.patientName || row.patientCode)}: ${esc(row.reason)}</li>`).join('')}</ul>${blocked.length > 10 ? `<p>Showing the first 10 of ${blocked.length} affected appointments.</p>` : ''}`);
        }
        confirm.disabled = Boolean(wrongDate) || blocked.length > 0 || !(result.changes.length || result.wouldAssumeAcceptedVisits || batch);
        if (showEmpty && blocked.length) message('Resolve the listed lookup or status issues, then reopen this preview.',true);
        else if (showEmpty && confirm.disabled && !wrongDate) message('Nothing to push. Save the schedule and resolve pending staff requests first.');
      } catch (error) { if (dialog.isConnected) message(error.message,true); }
    }
    confirm.onclick = async () => {
      if (busy) return;
      busy = true; confirm.disabled = true; close.disabled = true;
      confirm.textContent = 'Pushing…';
      message('Keep this window open while Zoho confirms the records.');
      try {
        const result = await post(options.api,'/api/zoho/export/push',{date});
        message(`Push complete: ${result.created} added, ${result.updated} updated, ${result.reconciled} already matched. ${result.assumedAcceptedVisits} unanswered visit(s) accepted. ${result.awaitingStaff.length} appointment(s) still need staff review.`);
        confirm.hidden = true; close.textContent = 'Done';
        await refreshPreview(false);
      } catch (error) {
        await refreshPreview();
        message(`${error.message} Refresh or retry this date to continue safely.`,true);
        confirm.textContent = 'Retry push';
      } finally {
        busy = false; close.disabled = false;
        options.onChanged().catch(() => {});
      }
    };
    refreshPreview();
  }

  return {mountAppointment,mountOperations,mountCalendar};
})();
