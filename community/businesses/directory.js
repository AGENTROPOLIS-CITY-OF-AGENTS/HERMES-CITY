const node = (id) => document.getElementById(id);
const isText = (s) => typeof s === 'string' && s.trim().length > 0;
function validEntry(entry) {
  if (!entry || !['id', 'name', 'website', 'location'].every((key) => isText(entry[key])) ||
      !Array.isArray(entry.industries) || !entry.industries.length || !entry.industries.every(isText)) return false;
  try {
    const url = new URL(entry.website);
    return url.protocol === 'https:' && !url.username && !url.password;
  } catch { return false; }
}
function fromText(tag, value) {
  const result = document.createElement(tag);
  result.textContent = value;
  return result;
}
function options(select, values) {
  for (const value of [...new Set(values)].sort()) {
    const option = fromText('option', value);
    option.value = value;
    select.append(option);
  }
}
async function start() {
  const response = await fetch(new URL('./directory.json', window.location.href), { credentials: 'omit' });
  if (!response.ok) throw new Error('Directory download failed');
  const data = await response.json();
  if (data?.version !== 1 || !Array.isArray(data.entries) || !data.entries.every(validEntry) ||
      new Set(data.entries.map(({id}) => id)).size !== data.entries.length) throw new Error('Invalid directory projection');
  const entries = data.entries;
  const [industry, location] = [node('industry'), node('location')];
  options(industry, entries.flatMap((r) => r.industries));
  options(location, entries.map((r) => r.location));
  node('filters').hidden = entries.length === 0;
  const render = () => {
    const filtered = entries.filter((r) => (!industry.value || r.industries.includes(industry.value)) &&
      (!location.value || r.location === location.value));
    node('results').replaceChildren(...filtered.map((r) => {
      const card = document.createElement('article');
      card.className = 'card';
      const link = fromText('a', 'Visit website');
      link.href = r.website;
      link.rel = 'noopener noreferrer';
      card.append(fromText('h3', r.name),fromText('p',r.location),fromText('p',r.industries.join(' · ')),link);
      return card;
    }));
    node('status').textContent = !entries.length ? 'No listings are available.' :
      (filtered.length ? `${filtered.length} listing(s)` : 'No listings match these filters.');
  };
  industry.addEventListener('change',render);
  location.addEventListener('change',render);
  render();
}
start().catch(() => { node('status').textContent = 'Directory unavailable.'; });
