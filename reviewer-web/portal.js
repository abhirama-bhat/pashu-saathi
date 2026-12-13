import {installLanguageSwitch, translate as t} from './locale.js';

const byId = id => document.getElementById(id);
const login = byId('login');
const notice = byId('notice');
const palette = byId('palette');
const sessionKey = 'pashu-dashboard-session';
let auth = sessionStorage.getItem(sessionKey) || '';
let staffDashboard = null;
let cases = [];
let history = false;
let generation = 0;
let openCaseId = null;
let alertAudio;
let alertsEnabled = false;
const seenEmergencies = new Set();

function pendingEmergencies() {
  return cases.filter(row => row.contact_priority === 'priority' && !['closed', 'acknowledged'].includes(row.status));
}

byId('emergency-alerts').onclick = () => {
  alertsEnabled = !alertsEnabled;
  byId('emergency-alerts').setAttribute('aria-pressed', String(alertsEnabled));
  if (!alertsEnabled) return;
  for (const row of pendingEmergencies()) seenEmergencies.add(row.id);
  if ('AudioContext' in window) {
    try {
      alertAudio ??= new AudioContext();
      alertAudio.resume().catch(() => {});
    } catch {}
  }
  if ('Notification' in window && Notification.permission === 'default') {
    Notification.requestPermission().catch(() => {});
  }
};

function updateEmergencyAlerts() {
  const pending = pendingEmergencies();
  const button = byId('emergency-queue');
  button.hidden = pending.length === 0;
  button.textContent = t('Open emergency requests') + ' · ' + pending.length;
  button.onclick = () => selectView('open', pending[0]);
  if (!alertsEnabled || !pending.some(row => !seenEmergencies.has(row.id))) return;
  for (const row of pending) seenEmergencies.add(row.id);
  if (alertAudio?.state === 'running') {
    const now = alertAudio.currentTime;
    const tone = alertAudio.createOscillator();
    const gain = alertAudio.createGain();
    tone.frequency.setValueAtTime(660, now);
    gain.gain.setValueAtTime(0.12, now);
    gain.gain.exponentialRampToValueAtTime(0.001, now + 0.35);
    tone.connect(gain).connect(alertAudio.destination);
    tone.start(now);
    tone.stop(now + 0.35);
  }
  if ('Notification' in window && Notification.permission === 'granted') {
    try {
      const notice = new Notification(t('New emergency contact request'), {
        body: t('Open the reviewer dashboard to see the request.'), tag: 'pashu-emergency',
      });
      notice.onclick = () => { window.focus(); button.click(); };
    } catch {}
  }
}
function element(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}

async function request(action = '', body) {
  const response = await fetch('/api/reviewer' + action, {
    method: body ? 'POST' : 'GET',
    headers: {Authorization: auth, 'Content-Type': 'application/json'},
    body: body ? JSON.stringify(body) : undefined,
    cache: 'no-store',
  });
  if (response.status === 401) throw new Error(t('Check your Telegram code or sign in again.'));
  if (response.status === 409) throw new Error(t('This case changed. Refresh to see its current status.'));
  if (!response.ok) throw new Error(t('The case service is unavailable. Try again shortly.'));
  return response.json();
}

async function load() {
  const current = ++generation;
  const previous = cases.find(row => row.id === openCaseId);
  const data = await request();
  if (current !== generation) return;
  byId('entrance').hidden = true;
  if (data.role === 'admin' || data.role === 'cooperative') {
    staffDashboard = data;
    byId('registry').hidden = true;
    byId('staff-dashboard').hidden = false;
    byId('staff-notice').textContent = '';
    renderStaffDashboard();
    return;
  }
  staffDashboard = null;
  byId('staff-dashboard').hidden = true;
  cases = data.cases;
  byId('entrance').hidden = true;
  byId('registry').hidden = false;
  byId('connection').textContent = t('Case service connected');
  byId('connection').dataset.online = 'true';
  notice.textContent = '';
  render();
  const openCase = cases.find(row => row.id === openCaseId);
  const photoPanel = byId('photo-analysis');
  if (openCase && previous && (openCase.status !== previous.status || openCase.cash_fee !== previous.cash_fee
      || JSON.stringify(openCase.location) !== JSON.stringify(previous.location)
      || JSON.stringify(openCase.farmer_contact) !== JSON.stringify(previous.farmer_contact))) {
    selectView(openCase.status === 'closed' ? 'history' : 'open', openCase);
  } else if (openCase && photoPanel) {
    renderPhotoAnalysis(photoPanel, openCase);
  }
  if (!openCase) {
    const linked = cases.find(row => '#report=' + encodeURIComponent(row.id) === location.hash);
    if (linked) selectView(linked.status === 'closed' ? 'history' : 'open', linked);
    else if (openCaseId) clearReport();
  }
}

function renderStaffDashboard() {
  const {role, metrics} = staffDashboard;
  const currency = paise => new Intl.NumberFormat('en-IN', {style: 'currency', currency: 'INR'}).format(paise / 100);
  const rows = role === 'admin'
    ? [['Farmer registrations', metrics.farmers], ['Registered animals', metrics.animals ?? 0],
       ['Open cases', metrics.open_cases], ['Outcomes recorded', metrics.closed_cases], ['Pending emergency requests', metrics.pending_emergencies ?? 0],
       ['Commission payable', currency(metrics.payable_paise)], ['Commission collected', currency(metrics.collected_paise)]]
    : [['Associated reviewers', metrics.reviewers], ['Pending consultations', metrics.pending_cases ?? 0],
       ['Active consultations', metrics.active_cases ?? 0], ['Consented consultations completed', metrics.closed_cases],
       ['Emergency contact requests', metrics.emergency_cases ?? 0]];
  byId('staff-title').textContent = t(role === 'admin' ? 'Administrator dashboard' : 'Cooperative dashboard');
  byId('staff-metrics').replaceChildren(...rows.map(([label, value]) => {
    const metric = element('p', '');
    metric.append(element('strong', value), ' ', element('span', t(label)));
    return metric;
  }));
  const campaigns = byId('vaccination-campaigns');
  campaigns.hidden = role !== 'cooperative';
  if (role === 'cooperative') renderCampaigns(staffDashboard.areas || [], staffDashboard.campaigns || []);
  renderRecommendations(role, staffDashboard.recommendations || []);
  const management = byId('stakeholder-management');
  management.hidden = role !== 'admin' || !staffDashboard.stakeholder_management;
  management.replaceChildren();
  if (!management.hidden) renderStakeholders(management, staffDashboard.stakeholders, staffDashboard.reviewer_roster);
  const commissions = byId('commission-register');
  commissions.hidden = role !== 'admin';
  commissions.replaceChildren();
  if (role === 'admin') {
    commissions.append(element('h2', t('Commission register')));
    const rateForm = element('form', '');
    const rateLabel = element('label', t('Commission rate for new quotes (%)'));
    const rate = element('input', '');
    Object.assign(rate, {type: 'number', min: '0', max: '100', step: '0.01', required: true});
    rate.value = String((staffDashboard.commission_rate_bps ?? 500) / 100);
    rateLabel.append(rate);
    const saveRate = element('button', t('Save rate'));
    rateForm.append(rateLabel, saveRate);
    rateForm.onsubmit = async event => {
      event.preventDefault();
      saveRate.disabled = true;
      try {
        await request('/commission-rate', {rate_bps: Math.round(rate.valueAsNumber * 100)});
        await load();
      } catch (error) {
        byId('staff-notice').textContent = error.message;
        saveRate.disabled = false;
      }
    };
    commissions.append(rateForm);
    for (const row of staffDashboard.commissions || []) {
      const form = element('form', '');
      const label = element('label', row.case_id + ' · ' + currency(row.payable_paise) + ' · ' + t('Collected in rupees'));
      const amount = element('input', '');
      amount.type = 'number';
      amount.min = '0';
      amount.max = String(row.payable_paise / 100);
      amount.step = '0.01';
      amount.value = String(row.collected_paise / 100);
      amount.required = true;
      label.append(amount);
      const save = element('button', t('Record collection'));
      form.append(label, save);
      form.onsubmit = async event => {
        event.preventDefault();
        save.disabled = true;
        try {
          await request('/commission', {id: row.case_id, collected_paise: Math.round(amount.valueAsNumber * 100)});
          await load();
        } catch (error) {
          byId('staff-notice').textContent = error.message;
          save.disabled = false;
        }
      };
      commissions.append(form);
    }
  }
}

function renderStakeholders(section, accounts, roster) {
  section.append(element('h2', t('Stakeholder accounts')));
  const form = element('form', '');
  const fields = {};
  function field(key, labelText, tag = 'input') {
    const label = element('label', t(labelText));
    const control = element(tag, '');
    label.append(control);
    form.append(label);
    fields[key] = control;
    return label;
  }
  field('chatId', 'Telegram chat ID');
  Object.assign(fields.chatId, {required: true, inputMode: 'numeric', pattern: '[0-9]{1,16}'});
  field('name', 'Account name');
  Object.assign(fields.name, {required: true, maxLength: 80});
  field('role', 'Account role', 'select');
  for (const role of ['reviewer', 'cooperative']) {
    const option = element('option', t(role === 'reviewer' ? 'Reviewer' : 'Cooperative'));
    option.value = role;
    fields.role.append(option);
  }
  field('enabled', 'Account enabled');
  Object.assign(fields.enabled, {type: 'checkbox', checked: true});
  const vipLabel = field('vip', 'Priority emergency reviewer');
  fields.vip.type = 'checkbox';
  const areasLabel = field('areas', 'Service areas, separated by commas');
  const reviewersLabel = field('reviewers', 'Associated reviewer IDs', 'select');
  fields.reviewers.multiple = true;
  for (const id of roster) {
    const match = accounts.find(account => account.chat_id === id);
    const option = element('option', match ? match.display_name + ' · ' + id : String(id));
    option.value = id;
    fields.reviewers.append(option);
  }
  const consentLabel = field('consent', 'Account holder agreed to participate');
  Object.assign(fields.consent, {type: 'checkbox', required: true});
  const syncRole = () => {
    const reviewer = fields.role.value === 'reviewer';
    vipLabel.hidden = !reviewer;
    areasLabel.hidden = reviewersLabel.hidden = reviewer;
  };
  fields.role.onchange = syncRole;
  syncRole();
  const save = element('button', t('Save account'));
  const cancel = element('button', t('Cancel account edit'));
  Object.assign(cancel, {type: 'button', className: 'quiet', hidden: true});
  cancel.onclick = () => {
    form.reset();
    fields.chatId.readOnly = false;
    fields.role.disabled = false;
    fields.consent.required = true;
    consentLabel.hidden = false;
    cancel.hidden = true;
    syncRole();
    fields.chatId.focus();
  };
  form.append(save, cancel);
  form.onsubmit = async event => {
    event.preventDefault();
    const reviewer = fields.role.value === 'reviewer';
    const data = {
      chat_id: Number(fields.chatId.value), display_name: fields.name.value, role: fields.role.value,
      enabled: fields.enabled.checked, vip: reviewer && fields.vip.checked,
      areas: reviewer ? [] : fields.areas.value.split(',').map(area => area.trim()).filter(Boolean),
      reviewer_ids: reviewer ? [] : [...fields.reviewers.selectedOptions].map(option => Number(option.value)),
      consent_confirmed: fields.consent.checked,
    };
    save.disabled = true;
    try {
      await request('/stakeholder', data);
      await load();
    } catch (error) {
      byId('staff-notice').textContent = error.message;
      save.disabled = false;
    }
  };
  section.append(form);
  for (const account of accounts) {
    const item = element('article', '');
    item.append(element('h3', account.display_name), element('p', String(account.chat_id)));
    item.append(element('p', t(account.enabled ? 'Enabled' : 'Disabled')));
    const edit = element('button', t('Edit account'));
    edit.onclick = () => {
      fields.chatId.value = account.chat_id;
      fields.chatId.readOnly = true;
      fields.name.value = account.display_name;
      fields.role.value = account.role;
      fields.role.disabled = true;
      fields.enabled.checked = Boolean(account.enabled);
      fields.vip.checked = Boolean(account.vip);
      fields.areas.value = account.areas.join(', ');
      for (const option of fields.reviewers.options) option.selected = account.reviewer_ids.includes(Number(option.value));
      fields.consent.required = false;
      consentLabel.hidden = true;
      cancel.hidden = false;
      syncRole();
      fields.name.focus();
    };
    item.append(edit);
    section.append(item);
  }
}

function renderRecommendations(role, recommendations) {
  const section = byId('reviewer-recommendations');
  section.replaceChildren();
  if (role === 'cooperative' && staffDashboard.associated_reviewers?.length) {
    const reviewers = element('ul', '');
    staffDashboard.associated_reviewers.forEach((name, index) => {
      reviewers.append(element('li', name || (t('Reviewer') + ' ' + (index + 1))));
    });
    section.append(element('h2', t('Associated reviewers')), reviewers);
  }
  section.append(element('h2', t('Reviewer recommendations')));
  async function send(path, data, button) {
    button.disabled = true;
    try {
      await request(path, data);
      await load();
    } catch (error) {
      byId('staff-notice').textContent = error.message;
      button.disabled = false;
    }
  }
  if (role === 'cooperative') {
    const form = element('form', '');
    const name = element('input', '');
    Object.assign(name, {required: true, maxLength: 80});
    const nominee = element('input', '');
    Object.assign(nominee, {inputMode: 'numeric', pattern: '[0-9]{1,16}', required: true});
    const consent = element('input', '');
    Object.assign(consent, {type: 'checkbox', required: true});
    for (const [text, control] of [
      ['Reviewer name', name], ['Reviewer Telegram chat ID', nominee], ['Reviewer agreed to be recommended', consent],
    ]) {
      const label = element('label', t(text));
      label.append(control);
      form.append(label);
    }
    const button = element('button', t('Send recommendation'));
    form.append(button);
    form.onsubmit = event => {
      event.preventDefault();
      send('/recommend-reviewer', {name: name.value, nominee: Number(nominee.value), consent_confirmed: consent.checked}, button);
    };
    section.append(form);
  }
  const labels = {pending: 'Pending decision', approved: 'Approved for onboarding', declined: 'Declined'};
  for (const row of recommendations) {
    const item = element('article', '');
    item.append(element('h3', row.display_name), element('p', t(labels[row.state])));
    if (role === 'admin') {
      item.append(element('p', String(row.nominee_chat_id)));
      if (row.state === 'pending') {
        for (const [decision, label] of [['approved', 'Approve recommendation'], ['declined', 'Decline recommendation']]) {
          const button = element('button', t(label));
          button.onclick = () => send('/decide-recommendation', {id: row.id, decision}, button);
          item.append(button);
        }
      }
    }
    section.append(item);
  }
}

function renderCampaigns(areas, records) {
  const section = byId('vaccination-campaigns');
  section.replaceChildren(element('h2', t('Vaccination schedules')));
  if (!areas.length) {
    section.append(element('p', t('No service areas assigned.')));
    return;
  }
  const form = element('form', '');
  const area = element('select', '');
  area.name = 'area';
  for (const value of areas) area.append(element('option', value));
  const fields = [['Service area', area]];
  for (const [name, label, type] of [
    ['vaccine', 'Vaccine name', 'text'], ['venue', 'Venue', 'text'], ['starts_at', 'Date and time (IST)', 'datetime-local'],
  ]) {
    const input = element('input', '');
    input.name = name;
    input.type = type;
    input.required = true;
    if (type === 'text') input.maxLength = name === 'vaccine' ? 80 : 160;
    fields.push([label, input]);
  }
  let editing = null;
  const submit = element('button', t('Save schedule'));
  for (const [label, control] of fields) {
    const wrapper = element('label', t(label));
    wrapper.append(control);
    form.append(wrapper);
  }
  form.append(submit);
  form.onsubmit = async event => {
    event.preventDefault();
    submit.disabled = true;
    try {
      const data = Object.fromEntries(new FormData(form));
      if (editing !== null) data.id = editing;
      await request('/vaccination-save', data);
      await load();
    } catch (error) {
      byId('staff-notice').textContent = error.message;
      submit.disabled = false;
    }
  };
  section.append(form);
  for (const row of records) {
    const item = element('article', '');
    item.append(element('h3', row.vaccine), element('p', [row.area, row.venue, row.starts_at.slice(0, 16)].join(' · ')));
    item.append(element('p', row.cancelled ? t('Cancelled') :
      [t('Confirmed'), row.completed || 0, t('Missed'), row.missed || 0, t('Unconfirmed'), row.unconfirmed || 0].join(' · ')));
    if (!row.cancelled && new Date(row.starts_at) > new Date()) {
      const edit = element('button', t('Edit schedule'));
      edit.onclick = () => {
        editing = row.id;
        area.value = row.area.trim().toLowerCase().replace(/\s+/g, ' ');
        form.elements.vaccine.value = row.vaccine;
        form.elements.venue.value = row.venue;
        form.elements.starts_at.value = row.starts_at.slice(0, 16);
        form.elements.vaccine.focus();
      };
      const cancel = element('button', t('Cancel schedule'));
      cancel.onclick = async () => {
        cancel.disabled = true;
        try {
          await request('/vaccination-cancel', {id: row.id});
          await load();
        } catch (error) {
          byId('staff-notice').textContent = error.message;
          cancel.disabled = false;
        }
      };
      item.append(edit, ' ', cancel);
    }
    section.append(item);
  }
}

function renderPhotoAnalysis(panel, row) {
  panel.replaceChildren();
  if (!(row.photo_count ?? (row.photo_assessments || []).length)) {
    panel.hidden = true;
    return;
  }
  panel.hidden = false;
  panel.append(element('h3', t('Photo evidence')), element('p', t('View the original photo in the assigned Telegram report.')));
  for (const result of row.photo_analysis || []) {
    if (result.status !== 'ready') {
      panel.append(element('p', result.status === 'pending' ? t('Photo analysis pending.') : t('Photo analysis unavailable.')));
      continue;
    }
    panel.append(element('h3', t('AI photo observations')));
    const notes = element('ul', '');
    for (const finding of result.findings) notes.append(element('li', finding));
    panel.append(notes.childElementCount ? notes : element('p', t('No clear findings reported by the model.')));
    const confidence = {low: 'Low model confidence', medium: 'Medium model confidence', high: 'High model confidence'};
    const conditions = element('ul', '');
    for (const condition of result.possible_conditions || []) {
      if (typeof condition.name === 'string' && Object.hasOwn(confidence, condition.confidence)) {
        conditions.append(element('li', condition.name + ' · ' + t(confidence[condition.confidence])));
      }
    }
    if (conditions.childElementCount) panel.append(element('h3', t('Possible conditions for review')), conditions);
    const note = element('p', [t('Unverified model observations.'), result.limitations].filter(Boolean).join(' '));
    note.className = 'evidence-note';
    panel.append(note);
  }
}

async function act(action, body, button, status) {
  button.disabled = true;
  try {
    await request(action, body);
    await load();
    const row = cases.find(item => item.id === body.id);
    if (row) selectView(row.status === 'closed' ? 'history' : 'open', row);
    byId('workspace-notice').textContent = ['/fee', '/fee-correction'].includes(action)
      ? t('Cash fee queued for Telegram.') : t('Case updated.');
  } catch (error) {
    status.textContent = error.message;
    button.disabled = false;
  }
}

function openReport(row) {
  openCaseId = row.id;
  window.history.replaceState(null, '', '#report=' + encodeURIComponent(row.id));
  document.querySelector('.investigation').classList.add('has-selection');
  const title = element('h2', row.animal_name || t('Unregistered animal'));
  const status = element('p', '');
  status.setAttribute('role', 'status');
  const details = byId('details');
  const photoPanel = element('section', '');
  photoPanel.id = 'photo-analysis';
  renderPhotoAnalysis(photoPanel, row);
  const meta = element('p', row.id);
  meta.className = 'entry-label';
  const observation = element('section', '');
  const observationText = row.observation || (row.photo_count ? t('Photo-only report.') : t('No caretaker description added.'));
  observation.append(element('h3', t('Caretaker observation')), element('p', observationText));
  details.replaceChildren(meta, title, statusBadge(row.status), observation, photoPanel, status);
  if (row.contact_priority === 'priority') {
    const priority = element('p', t('Emergency contact requested'));
    priority.className = 'priority-request';
    details.insertBefore(priority, observation);
  }
  if (row.location) {
    const location = element('section', '');
    location.append(element('h3', t('Case location')));
    if (row.location.landmark) location.append(element('p', row.location.landmark));
    if (Number.isFinite(row.location.latitude) && Number.isFinite(row.location.longitude)) {
      const map = element('a', t('Open map'));
      map.href = 'https://www.openstreetmap.org/?mlat=' + row.location.latitude + '&mlon=' + row.location.longitude;
      map.target = '_blank';
      map.rel = 'noopener noreferrer';
      location.append(map);
    }
    details.append(location);
  }
  if (row.farmer_contact) {
    const contact = element('section', '');
    const phone = row.farmer_contact.phone;
    contact.append(element('h3', t('Farmer contact')), element('p', row.farmer_contact.name));
    if (/^\+?[0-9]{8,15}$/.test(phone)) {
      const call = element('a', phone);
      call.href = 'tel:' + phone;
      contact.append(call);
    }
    details.append(contact);
  }
  if (row.cash_fee != null) {
    const fee = element('div', '');
    fee.className = 'fee-strip';
    fee.append(element('span', t('Cash consultation fee')), element('strong', '₹' + row.cash_fee));
    details.append(fee);
  }
  if (row.outcome) details.append(element('p', t('Outcome') + ' · ' + t(row.outcome.replace('_', ' '))));
  if (['awaiting_human_ack', 'delivery_unconfirmed', 'sending_contact'].includes(row.status)) {
    const button = element('button', t('Acknowledge receipt'));
    button.onclick = () => act('/ack', {id: row.id}, button, status);
    details.append(button);
  }
  if (row.can_quote) {
    const form = element('form', '');
    const correction = row.cash_fee != null;
    const label = element('label', t(correction ? 'Corrected cash fee in rupees' : 'Cash consultation fee in rupees'));
    const amount = element('input', '');
    Object.assign(amount, {type: 'number', min: '1', max: '1000000', step: '1', required: true});
    label.append(amount);
    const button = element('button', t(correction ? 'Send corrected fee' : 'Send cash fee'));
    form.append(label);
    const reason = element('input', '');
    if (correction) {
      const reasonLabel = element('label', t('Reason for correction'));
      Object.assign(reason, {type: 'text', required: true, maxLength: 200});
      reasonLabel.append(reason);
      form.append(reasonLabel);
    }
    form.append(button);
    form.onsubmit = event => {
      event.preventDefault();
      const data = {id: row.id, rupees: amount.valueAsNumber};
      if (correction) {
        Object.assign(data, {previous: row.cash_fee, reason: reason.value});
      }
      act(correction ? '/fee-correction' : '/fee', data, button, status);
    };
    details.append(form);
  }
  if (row.status === 'acknowledged') {
    for (const outcome of ['completed', 'follow_up']) {
      const button = element('button', outcome === 'completed' ? t('Mark completed') : t('Record follow-up'));
      button.onclick = () => act('/outcome', {id: row.id, outcome}, button, status);
      details.append(button, ' ');
    }
  }
  render();
}

function statusLabel(status) {
  return {awaiting_human_ack: t('Needs acknowledgement'), delivery_unconfirmed: t('Delivery unconfirmed'),
    acknowledged: t('Acknowledged'), closed: t('Outcome recorded')}[status] || status.replaceAll('_', ' ');
}

function statusBadge(status) {
  const badge = element('span', statusLabel(status));
  badge.className = 'status-badge';
  badge.dataset.state = status;
  return badge;
}

function clearReport() {
  openCaseId = null;
  window.history.replaceState(null, '', location.pathname + location.search);
  document.querySelector('.investigation').classList.remove('has-selection');
  byId('details').replaceChildren(element('p', t('Select a report to inspect its observations and actions.')));
}

function selectView(next, row) {
  history = next === 'history';
  for (const id of ['open', 'history', 'guide-nav']) {
    if (id === next) byId(id).setAttribute('aria-current', 'page');
    else byId(id).removeAttribute('aria-current');
  }
  byId('view-title').textContent = {open: t('Field intelligence'), history: t('Animal history'),
    'guide-nav': t('Reviewer guide')}[next];
  byId('case-view').hidden = !['open', 'history'].includes(next);
  byId('guide').hidden = next !== 'guide-nav';
  byId('queue-filter').hidden = history;
  byId('queue-filter').labels[0].hidden = history;
  if (row) openReport(row);
  else {
    clearReport();
    render();
  }
}

function render() {
  updateEmergencyAlerts();
  const search = byId('search').value.trim().toLowerCase();
  const filter = history ? 'all' : byId('queue-filter').value;
  const matching = cases.filter(row => (row.status === 'closed') === history &&
    (filter === 'all' || (filter === 'acknowledged') === (row.status === 'acknowledged')) &&
    [row.animal_name, row.animal_id, row.id].some(value => String(value ?? '').toLowerCase().includes(search)))
    .sort((left, right) => Number(right.contact_priority === 'priority') - Number(left.contact_priority === 'priority'));
  const list = byId('cases');
  list.replaceChildren();
  for (const row of matching) {
    const card = element('article', '');
    const button = element('button', '');
    button.type = 'button';
    button.setAttribute('aria-pressed', String(row.id === openCaseId));
    button.append(element('strong', row.animal_name || t('Unregistered animal')),
      statusBadge(row.status), element('span', row.id));
    if (row.contact_priority === 'priority') {
      const priority = element('span', t('Emergency contact requested'));
      priority.className = 'priority-request';
      button.append(priority);
    }
    if (row.next_attempt_at) {
      const due = new Date(row.next_attempt_at).toLocaleString(document.documentElement.lang === 'kn' ? 'kn-IN' : 'en-IN', {timeZone: 'Asia/Kolkata'});
      button.append(element('span', t('Next routing check') + ' · ' + due + ' IST'));
    }
    button.onclick = () => openReport(row);
    card.append(button);
    list.append(card);
  }
  if (!matching.length) {
    const empty = element('p', t('No matching reports.'));
    empty.className = 'empty';
    list.append(empty);
  }
  const counts = [
    [t('Need acknowledgement'), cases.filter(row => !['acknowledged', 'closed'].includes(row.status)).length],
    [t('In review'), cases.filter(row => row.status === 'acknowledged').length],
    [t('Outcomes recorded'), cases.filter(row => row.status === 'closed').length],
  ];
  byId('summary').replaceChildren(...counts.map(([label, count]) => {
    const metric = element('div', '');
    metric.append(element('strong', count), element('span', label));
    return metric;
  }));
  byId('activity').replaceChildren(...[...cases].sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at))
    .slice(0, 4).map(row => element('li', row.id + ' · ' + statusLabel(row.status) + ' · ' +
      new Date(row.updated_at).toLocaleString(document.documentElement.lang === 'kn' ? 'kn-IN' : 'en-IN', {timeZone: 'Asia/Kolkata'}) + ' IST')));
}

let codeRequested = false;
async function requestCode(contact) {
  await request('/send-code', {contact});
  codeRequested = true;
  byId('entrance').classList.add('verifying');
  byId('otp-label').hidden = false;
  byId('resend').hidden = false;
  byId('login-action').textContent = t('Verify and sign in');
  login.elements.code.focus();
  notice.textContent = t('Check the bot chat for your code. You can request another after one minute.');
}
byId('resend').onclick = () => requestCode(login.elements.contact.value.trim())
  .catch(error => { notice.textContent = error.message; });
login.onsubmit = async event => {
  event.preventDefault();
  const data = new FormData(login);
  try {
    const contact = data.get('contact').trim();
    if (!codeRequested) {
      await requestCode(contact);
      return;
    }
    const {token} = await request('/verify-code', {contact, code: data.get('code')});
    auth = 'Basic ' + btoa(contact + ':' + token);
    await load();
    sessionStorage.setItem(sessionKey, auth);
    if (!staffDashboard && !location.hash) selectView('open');
    login.reset();
  } catch (error) {
    auth = '';
    notice.textContent = error.message;
  }
};
for (const id of ['open', 'history', 'guide-nav']) {
  byId(id).onclick = () => selectView(id);
}
byId('back-to-list').onclick = () => { clearReport(); render(); byId('search').focus(); };
byId('search').oninput = render;
byId('queue-filter').onchange = render;
function offline(error) {
  if (staffDashboard) {
    byId('staff-notice').textContent = error.message;
    return;
  }
  byId('connection').dataset.online = 'false';
  byId('connection').textContent = t('Case service unavailable');
  byId('workspace-notice').textContent = error.message;
}
byId('refresh').onclick = () => load().catch(offline);
byId('staff-refresh').onclick = () => load().catch(offline);
function resetSession() {
  generation++;
  auth = '';
  alertsEnabled = false;
  seenEmergencies.clear();
  byId('emergency-alerts').setAttribute('aria-pressed', 'false');
  byId('emergency-queue').hidden = true;
  staffDashboard = null;
  sessionStorage.removeItem(sessionKey);
  codeRequested = false;
  byId('entrance').classList.remove('verifying');
  byId('otp-label').hidden = true;
  byId('resend').hidden = true;
  byId('login-action').textContent = t('Send Telegram code');
  cases = [];
  byId('cases').replaceChildren();
  byId('details').replaceChildren();
  clearReport();
  byId('registry').hidden = true;
  byId('staff-dashboard').hidden = true;
  for (const id of ['staff-title', 'staff-metrics', 'vaccination-campaigns', 'commission-register',
    'reviewer-recommendations', 'stakeholder-management', 'staff-notice']) byId(id).replaceChildren();
  byId('entrance').hidden = false;
  login.elements.contact.focus();
}
function logout() {
  request('/logout', {}).catch(() => {});
  resetSession();
}
byId('logout').onclick = logout;
byId('staff-logout').onclick = logout;
function renderCommands() {
  const search = byId('command-input').value.trim().toLowerCase();
  const results = [
    [t('Open cases'), () => selectView('open')],
    [t('Animal history'), () => selectView('history')],
    [t('Reviewer guide'), () => selectView('guide-nav')],
    ...cases.map(row => [row.id + ' · ' + (row.animal_name || t('Unregistered animal')),
      () => selectView(row.status === 'closed' ? 'history' : 'open', row)]),
  ].filter(([label]) => label.toLowerCase().includes(search)).slice(0, 10);
  byId('command-results').replaceChildren(...results.map(([label, action]) => {
    const button = element('button', label);
    button.onclick = () => { palette.close(); action(); };
    return button;
  }));
}
function showCommands() {
  if (!auth || staffDashboard || palette.open) return;
  byId('command-input').value = '';
  renderCommands();
  palette.showModal();
  byId('command-input').focus();
}
byId('command').onclick = showCommands;
byId('command-input').oninput = renderCommands;
document.addEventListener('keydown', event => {
  if (auth && (event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault();
    showCommands();
  }
});
installLanguageSwitch(() => {
  byId('login-action').textContent = t(codeRequested ? 'Verify and sign in' : 'Send Telegram code');
  if (byId('connection').dataset.online) {
    byId('connection').textContent = t(byId('connection').dataset.online === 'true'
      ? 'Case service connected' : 'Case service unavailable');
  }
  const active = document.querySelector('nav button[aria-current="page"]');
  const selected = cases.find(row => row.id === openCaseId);
  const draftFee = byId('details').querySelector('input[type=number]')?.value;
  if (staffDashboard) renderStaffDashboard();
  else if (auth) selectView(active?.id || 'open', selected);
  const fee = byId('details').querySelector('input[type=number]');
  if (fee && draftFee != null) fee.value = draftFee;
});
if (auth) load().catch(() => resetSession());
setInterval(() => {
  if (auth && (alertsEnabled || !document.hidden)
      && !document.activeElement.closest('.queue, #staff-dashboard form')) load().catch(offline);
}, 15000);
