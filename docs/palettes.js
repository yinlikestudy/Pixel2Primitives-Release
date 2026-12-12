// Each lazy-loaded script supplies one vector preview with tagged fill colors.
const paletteAssets = Object.create(null);
const designs = [
  ['Coastal paper', 'Cool groups with a warm highlight', '85BCE6 8BD3C4 F4B586 C3BCF0 F2CE72 F09BA6'],
  ['Rose quartz', 'Soft categories', 'F093AC 8C9BEB FBC897 93D1D1 CBB0E6 E7DCCF'],
  ['Botanical', 'Natural, low-saturation groups', '92C6AB C8DB8D EDBD86 78B1BF EDA094 B9B4D9'],
  ['Blueprint', 'Blue tonal scale', 'DCEBF9 BBD9F3 93C2E9 74A9DC 5987C5 4466A6'],
  ['Sunlit clay', 'Warm and cool pairs', 'ED967F 95BED3 F3BF73 85C1AB D994AE B1A4DC'],
  ['Mineral', 'Muted categories', '8BB4B2 A8B4CF D69381 E5BF91 B8A0B8 BDC7A9'],
  ['Peach & iris', 'Two groups with paired tints', 'F99D80 A499E4 FFC7AA C8BBF1 FFE0CE E4DDF9'],
  ['Aurora', 'Bright categories', '66C9C3 909CFF FF9D9D F7D265 9BD891 DC99EA'],
  ['Fog to pine', 'Teal tonal scale', 'DCF2EC B9E6DC 91D4C7 70BEAF 4DA59F 328482']
].map(([name, note, hex]) => ({name,note,colors:hex.split(' ')}));

const figures = samples.filter(s => figureColors[s.id]);
const params = new URLSearchParams(location.hash.slice(1));
const storageKey = 'p2p.savedPalettes.v1';
const valid = hex => /^[0-9a-f]{6}$/i.test(hex);
const bytes = encoded => Uint8Array.from(atob(encoded), c => c.charCodeAt(0));
const preview = $('#slide');
let source, colors, svg, mode, previewUrl, timer, library = 'design';
let saved = [];
try {
  const parsed = JSON.parse(localStorage.getItem(storageKey));
  if (Array.isArray(parsed)) saved = parsed.filter(group =>
    Array.isArray(group) && group.length && group.length <= 6 && group.every(valid));
} catch { /* The rest of the editor also works with storage disabled. */ }

function notify(message) {
  clearTimeout(timer);
  $('#message').textContent = message;
  timer = setTimeout(() => $('#message').textContent = '', 3000);
}

function loadAsset(id) {
  return new Promise((resolve,reject) => {
    if (paletteAssets[id]) return resolve(paletteAssets[id]);
    const script = document.createElement('script');
    script.src = 'assets/palettes/' + id + '.js';
    script.onload = () => resolve(paletteAssets[id]);
    script.onerror = reject;
    document.head.append(script);
  });
}

async function openFigure(row, initial) {
  source = row;
  svg = '';
  preview.removeAttribute('src');
  $('#studio').setAttribute('aria-busy','true');
  $('#preview').disabled = true;
  $('#reference').textContent = row.venue + ' ' + row.year + ' · #' + row.id + ' ↗';
  $('#reference').href = 'dataset.html#figure=' + row.id;
  $('#title').textContent = $('#title').title = row.title;
  preview.alt = row.title;
  reset(initial);
  try {
    const asset = await loadAsset(row.id);
    if (source !== row) return;
    svg = fflate.strFromU8(fflate.gunzipSync(bytes(asset.svg)));
    update();
    $('#preview').disabled = false;
  } catch {
    if (source === row) notify('Could not open this slide. Check that the full website is extracted.');
  } finally {
    if (source === row) $('#studio').removeAttribute('aria-busy');
  }
}

function renderPreview() {
  if (!svg) return;
  const palette = mode === 'original' ? figureColors[source.id] : colors;
  const replacements = new Map(paletteAssets[source.id].keys.map((marker,i) =>
    [marker.toLowerCase(),palette[i]]));
  const painted = svg.replace(/fill="#([a-f0-9]{6})"/gi, (match, value) =>
    replacements.has(value.toLowerCase()) ? 'fill="#' + replacements.get(value.toLowerCase()) + '"' : match);
  if (previewUrl) URL.revokeObjectURL(previewUrl);
  previewUrl = URL.createObjectURL(new Blob([painted], {type:'image/svg+xml'}));
  preview.src = previewUrl;
}
function compare(value) {
  mode = value;
  for (const id of ['edited','original']) $('#'+id).setAttribute('aria-pressed',id === mode);
  renderPreview();
}

function savedIndex() {
  return saved.findIndex(set => set.join() === colors.join());
}

function update() {
  const index = savedIndex();
  $('#save').textContent = index < 0 ? '♡ Save' : '♥ Saved';
  $('#save').setAttribute('aria-pressed',index >= 0);
  $('#rotate').disabled = colors.length < 2;
  $('#manual').hidden = true;
  compare(colors.join() === figureColors[source.id].join() ? 'original' : 'edited');
}

function buildChips(name) {
  $('#name').textContent = name;
  $('#chips').replaceChildren();
  colors.forEach((hex,i) => {
    const wrap = document.createElement('div');
    wrap.className = 'chip';
    wrap.innerHTML = `<input type="color" aria-label="Choose color ${i+1}">
      <input class="hex" aria-label="Hex color ${i+1}" maxlength="7" spellcheck="false" pattern="#?[A-Fa-f0-9]{6}">`;
    const [pick, field] = wrap.children;
    pick.value = field.value = '#' + hex;
    const change = value => {
      if (!valid(value)) return;
      colors[i] = value.toUpperCase();
      $('#name').textContent = 'Custom palette';
      update();
    };
    pick.oninput = () => {
      field.value = pick.value.toUpperCase();
      change(pick.value.slice(1));
    };
    field.onfocus = () => field.select();
    field.oninput = () => {
      const value = field.value.replace(/^#/,'');
      if (valid(value)) {
        pick.value = '#' + value;
        change(value);
      }
    };
    field.onblur = () => field.value = '#' + colors[i];
    field.onkeydown = event => { if (event.key === 'Enter') field.blur(); };
    $('#chips').append(wrap);
  });
  update();
}

function reset(initial) {
  const original = figureColors[source.id];
  const custom = initial && initial.length === original.length && initial.every(valid);
  colors = custom ? initial.map(v=>v.toUpperCase()) : [...original];
  buildChips(custom ? 'Custom palette' : 'Figure colors');
}

function applyPalette(set) {
  const original = figureColors[source.id];
  colors = original.map((c,i)=>set.colors[i] || c);
  buildChips(set.name);
  $('#studio').scrollIntoView({block:'nearest'});
  if (set.colors.length !== colors.length) {
    const common = Math.min(colors.length,set.colors.length);
    notify('Applied the first ' + common + ' colors. Extra fills keep their original colors.');
  }
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    notify('Copied to clipboard');
  } catch {
    const field = $('#manual input');
    $('#manual').hidden = false;
    field.value = text;
    field.focus();
    field.select();
    field.onblur = () => $('#manual').hidden = true;
  }
}
function copyPalette() {
  const hex = colors.map(c=>'#'+c);
  const quoted = hex.map(c=>'"'+c+'"').join(', ');
  const formats = {
    HEX:hex.join(', '),Python:'colors = ['+quoted+']',R:'colors <- c('+quoted+')',
    CSS:':root { '+hex.map((c,i)=>'--p2p-'+(i+1)+': '+c+';').join(' ')+' }'
  };
  copyText(formats[$('#format').value]);
}

function save() {
  const index = savedIndex();
  if (index >= 0) saved.splice(index,1);
  else saved.unshift([...colors]);
  try {
    localStorage.setItem(storageKey,JSON.stringify(saved));
    notify(index < 0 ? 'Saved in this browser' : 'Removed from saved palettes');
  } catch { notify('Browser storage is unavailable. Changes last for this session.'); }
  update();
  if (library === 'saved') showCards();
}

function hue(hex) {
  const [r,g,b] = hex.match(/../g).map(v => parseInt(v,16));
  const max = Math.max(r,g,b), d = max - Math.min(r,g,b);
  if (d < 20) return '';
  const angle = (360 + 60 * (max===r ? (g-b)/d : max===g ? 2+(b-r)/d : 4+(r-g)/d))%360;
  return ['Red','Orange','Yellow','Green','Teal','Blue','Purple','Pink','Red'][
    [15,45,72,155,191,253,293,345,361].findIndex(v=>angle<v)];
}

function showCards() {
  $('#paper-tools').hidden = library !== 'paper';
  const grid = $('#cards');
  grid.replaceChildren();
  let sets = designs;
  if (library === 'saved') sets = saved.map((list,i) =>
    ({name:'Saved ' + (i+1), colors:list, note:'Apply to current figure'}));
  if (library === 'paper') {
    const q = $('#find').value.toLowerCase().trim().replace(/^#/,'');
    const filter = $('#hue').value;
    sets = figures.filter(row =>
      [row.title,row.id,row.venue,row.year].join(' ').toLowerCase().includes(q)
      && (!filter || figureColors[row.id].some(c => hue(c)===filter))
    ).map(row=>({name:row.venue+' '+row.year+' · #'+row.id, colors:figureColors[row.id], row}));
  }
  for (const set of sets) {
    const card = document.createElement('div');
    card.className='card';
    const pick = document.createElement('button');
    pick.className = 'pick';
    const open = () => {
      openFigure(set.row);
      $('#studio').scrollIntoView({block:'start'});
    };
    if (set.row) {
      const img = new Image();
      img.loading = 'lazy';
      img.alt = set.row.title;
      img.src = 'assets/dataset/'+set.row.id+'-thumb.webp';
      pick.append(img);
    }
    const ribbon = document.createElement('span');
    ribbon.className='ribbon';
    for (const color of set.colors) {
      const swatch = document.createElement('span');
      swatch.style.background = swatch.title = '#'+color;
      ribbon.append(swatch);
    }
    const label = document.createElement('strong');
    label.textContent = set.name;
    pick.append(ribbon,label);
    pick.onclick = set.row ? open : ()=>applyPalette(set);
    card.append(pick);
    if (set.row) {
      const actions = document.createElement('div');
      actions.className='row';
      actions.innerHTML = '<a class="paper-link" target="_blank" rel="noopener">Paper ↗</a><button class="apply">Use colors</button>';
      actions.querySelector('a').href = set.row.url;
      actions.querySelector('button').onclick = () => applyPalette(set);
      card.append(actions);
    } else {
      const note = document.createElement('small');
      note.textContent = set.note;
      pick.append(note);
    }
    grid.append(card);
  }
  if (!sets.length) grid.innerHTML = library === 'saved'
    ? '<p>Choose Save in the editor to keep a palette in this browser.</p>'
    : '<p>No matching papers. Try another hue or a shorter search.</p>';
}

document.querySelectorAll('[data-section]').forEach(button => {
  button.onclick = () => {
    library = button.dataset.section;
    document.querySelectorAll('[data-section]').forEach(b => b.setAttribute('aria-pressed',b===button));
    showCards();
  };
});
$('#find').oninput = $('#hue').onchange = showCards;
document.querySelector('[data-section="paper"]').textContent = 'From papers · ' + figures.length;
$('#original').onclick = () => compare('original');
$('#edited').onclick = () => compare('edited');
$('#gray').onchange = () => preview.classList.toggle('gray-preview',$('#gray').checked);
$('#preview').onclick = () => {
  dialog.querySelector('img').classList.toggle('gray-preview',$('#gray').checked);
  zoom(preview);
};
$('#reset').onclick = () => reset();
$('#rotate').onclick = () => { colors.unshift(colors.pop()); buildChips('Custom palette'); };
$('#save').onclick = save;
$('#copyColors').onclick = copyPalette;
$('#share').onclick = () => {
  const hash = '#figure=' + source.id + '&colors=' + colors.join('-');
  if (location.protocol === 'file:') {
    location.hash = hash;
    notify('Palette saved in the address bar. Bookmark it to reopen locally.');
  } else copyText(location.origin + location.pathname + hash);
};
if (location.protocol === 'file:') $('#share').textContent = 'Bookmark';
$('#prev').onclick = () => openFigure(figures[(figures.indexOf(source)+figures.length-1)%figures.length]);
$('#next').onclick = () => openFigure(figures[(figures.indexOf(source)+1)%figures.length]);
openFigure(figures.find(s=>s.id===params.get('figure')) || figures.find(s=>s.id==='002235') || figures[0],
  params.get('colors')?.split('-'));
showCards();
