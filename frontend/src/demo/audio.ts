// A four-bar instrumental sketch. Song numbers follow the artist order in records.txt.
const cache = new Map<number, string>();
export function sample(key: string) {
  const number = Number(key.match(/\d+$/)?.[0]) % 1000;
  const id = number === 161 ? 40 : number; // Two editions share this recording.
  if (!cache.has(id)) {
    if (cache.size >= 24) {
      const oldest = cache.keys().next().value!;
      URL.revokeObjectURL(cache.get(oldest)!);
      cache.delete(oldest);
    }
    cache.set(id, URL.createObjectURL(render(id)));
  }
  return cache.get(id)!;
}

function render(id: number) {
  const style = Math.floor((id - 1) / 4) % 5; // soul, jazz, indie, electronic, pop
  let seed = id * 9371;
  const random = () => ((seed = (Math.imul(1664525, seed) + 1013904223) >>> 0) / 4294967296);
  const rate = 22050;
  const beat = 60 / ([72, 94, 100, 124, 114][style] + Math.floor(random() * 10));
  const mix = new Float32Array(Math.round(16 * beat * rate));
  const root = 47 + id % 8;
  const sin = Math.sin;

  function note(start: number, beats: number, midi: number, gain: number, color: number) {
    const step = 2 * Math.PI * 440 * 2 ** ((midi - 69) / 12) / rate;
    const n = Math.floor(beats * beat * rate);
    const first = Math.round(start * beat * rate);
    for (let j = 0; j < n; j++) {
      const t = j / n, phase = step * j;
      const env = Math.min(1, j / 180) * (1-t) ** 2;
      const tone = sin(phase + color * (1-t) * sin(phase*2)) + .22 * sin(phase*2.002);
      mix[(first+j)%mix.length] += gain * tone * env;
    }
  }

  function drum(start: number, kick: boolean) {
    const first = Math.round(start * beat * rate);
    for (let j = 0; j < (kick ? 4800 : 1700); j++) {
      const t = j / rate;
      const wave = kick ? sin(310*t + 9*(1-Math.exp(-48*t))) : random()-.5;
      mix[(first+j)%mix.length] += wave * Math.exp(-t*(kick ? 19 : 59)) * (kick ? .28 : .105);
    }
  }

  const chords = [[0,4,7,11],[2,5,9,12],[5,9,12,16],[-3,0,4,7],[7,11,14,17]];
  const progression = [[0,3,1,4],[1,4,0,2],[3,2,0,4],[2,0,1,3]][id%4];
  const bright = [.14,.25,.48,.83,.63][style];
  progression.forEach((degree, bar) => {
    const at = bar * 4, chord = chords[degree];
    chord.forEach((n, i) => note(at+i*.034, 5, root+n, .095, bright));
    note(at, 2.7, root+chord[0]-12, .28, .16);
    note(at+2.5, 1.7, root+chord[2]-12, .22, .13);
    for (let j = 0; j < 4; j++) {
      if (style >= 3 || j%2===0) drum(at+j, true);
      drum(at+j+(style===1 ? .65 : .5), false);
      if (random() > (style===0 ? .42 : .18)) {
        const key = chord[Math.floor(random()*4)];
        note(at+j+(random() < .5 ? 0 : .5), 1.65, root+key+12, .135, bright+.25);
      }
    }
  });

  const file = new ArrayBuffer(44 + mix.length * 2), view = new DataView(file);
  const tag = (offset: number, value: string) => [...value].forEach((c, i) => view.setUint8(offset+i, c.charCodeAt(0)));
  const word = (offset: number, value: number) => view.setUint32(offset, value, true);
  tag(0,"RIFF"); word(4,file.byteLength-8); tag(8,"WAVEfmt "); word(16,16);
  word(20,0x10001); word(24,rate); word(28,2*rate); word(32,0x100002);
  tag(36,"data"); word(40,2*mix.length);
  mix.forEach((x, i) => view.setInt16(44+i*2, 30000 * Math.tanh(x), true));
  return new Blob([file], { type: "audio/wav" });
}
