const types = {
  shape: ['Shapes','形状', '#505bdf'],
  line: ['Connections','连接线', '#df395d'],
  text: ['Text','文字', '#00897c'],
  image: ['Images','图片', '#b96b00']
};
const enabled = new Set(Object.keys(types));
const asset = id => 'assets/dataset/' + id;
const search = $('#search');
const venue = $('#venue');
const strip = $('#strip');
const overlay = $('#boxes');
let matches = samples;
let current = 0;

$('#total').textContent = samples.length;
for (const name of [...new Set(samples.map(r => r.venue))].sort()) {
  venue.add(new Option(name, name));
}
for (const [type, [,,color]] of Object.entries(types)) {
  const button = document.createElement('button');
  button.style.setProperty('--layer', color);
  button.dataset.type = type;
  button.innerHTML = '<i></i><span></span><strong></strong>';
  button.onclick = () => {
    if (enabled.has(type)) enabled.delete(type);
    else enabled.add(type);
    draw();
  };
  $('#layers').append(button);
}

function draw() {
  const {id, counts} = matches[current];
  let visible = 0;
  let total = 0;
  overlay.replaceChildren();
  for (const button of $('#layers').children) {
    const type = button.dataset.type;
    const count = counts[type] || 0;
    total += count;
    button.setAttribute('aria-pressed', enabled.has(type));
    button.querySelector('strong').textContent = count;
    button.disabled = !count;
    if (!enabled.has(type) || !count) continue;
    const layer = new Image();
    layer.alt = '';
    layer.src = asset(id) + '-' + type + '.png';
    overlay.append(layer);
    visible += count;
  }
  $('#count').textContent = t(visible + ' of ' + total + ' elements visible', '已显示 ' + visible + ' / ' + total + ' 个元素');
}

function selectSample(index) {
  current = (index + matches.length) % matches.length;
  const row = matches[current];
  const base = asset(row.id);
  $('#position').textContent = (current + 1) + ' / ' + matches.length;
  mark(strip, current);
  const selected = strip.children[current];
  strip.scrollLeft = selected.offsetLeft - (strip.clientWidth - selected.offsetWidth) / 2;
  $('#metadata').textContent = `#${row.id} · ${row.venue} ${row.year}`;
  $('#paper-title').textContent = row.title + ' ↗';
  $('#paper-title').href = row.url;
  $('#recolor').href = pageLink('palettes.html#figure=' + row.id);
  $('.source img').src = $('#underlay').src = base + '-preview.webp';
  $('.render img').src = base + '-ppt.webp';
  draw();
}

function filterSamples() {
  const query = search.value.trim().toLowerCase().replace(/^#/, '');
  matches = samples.filter(r => (!venue.value || r.venue === venue.value)
    && [r.id,r.title,r.venue,r.year].join(' ').toLowerCase().includes(query));
  strip.replaceChildren();
  $('#previous').disabled = $('#next').disabled = matches.length < 2;
  $('#empty').hidden = !!matches.length;
  $('#sample').hidden = !matches.length;
  strip.hidden = !matches.length;
  $('#position').textContent = '0 / 0';
  matches.forEach((row, i) => {
    const button = document.createElement('button');
    button.title = row.title;
    button.innerHTML = `<img loading="lazy" alt="" src="${asset(row.id)}-thumb.webp">#${row.id}`;
    button.onclick = () => selectSample(i);
    strip.append(button);
  });
  if (matches.length) selectSample(0);
}
$('#previous').onclick = () => selectSample(current-1);
$('#next').onclick = () => selectSample(current+1);
$('#reset').onclick = () => {
  search.value = venue.value = '';
  filterSamples();
  search.focus();
};
search.oninput = venue.onchange = filterSamples;
for (const button of document.querySelectorAll('.figure')) {
  button.onclick = () => zoom(button.querySelector('img'));
}
function translateDataset() {
  for (const button of $('#layers').children) {
    const [en,zh] = types[button.dataset.type];
    button.querySelector('span').textContent = t(en,zh);
  }
}
document.addEventListener('p2p:language', () => {
  translateDataset();
  if (matches.length) draw();
});
translateDataset();
filterSamples();
const requested = samples.findIndex(row => row.id === new URLSearchParams(location.hash.slice(1)).get('figure'));
if (requested >= 0) selectSample(requested);
