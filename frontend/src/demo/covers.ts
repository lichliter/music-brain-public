// Each sleeve uses four inks, with different print patterns and crops per album.
const inks = [
  "342040 ff624c ffab58 ffecc2", "15264a 32acb7 95edcb ffe691", "252633 9284f9 ff9bac ffdc98",
  "f8ce91 bf3044 492656 fff5dd", "24264a 477beb e4bafd ff602c", "0d373d 51af89 fdc04d f9eacc",
  "e8d9fa 6d4fbd d13161 253257", "201a2e fba356 f05b98 f7f1de", "fbd9ac 0e7978 152e47 f85946",
];
const sleeves = new Map<number, string>();
export function cover(id: number) {
  if (sleeves.has(id)) return sleeves.get(id)!;
  const [bg, a, b, c] = inks[(id * 5 + Math.floor(id / 8)) % inks.length].split(" ").map(x => "#" + x);
  const turn = (id * 29) % 115;
  const many = (n: number, paint: (i: number) => string) => Array.from({ length: n }, (_, i) => paint(i)).join("");
  const disc = (x: number, y: number, r: number, fill: string) => `<circle cx="${x}" cy="${y}" r="${r}" fill="${fill}"/>`;
  const art = [
    () => disc(60, 42, 29, c) + many(7, i =>
      `<path d="M-5 ${44+i*9} q32 -22 62 -1 t58 -2 V105 H-5Z" fill="${[a,b,bg][i%3]}"/>`),
    () => many(10, i => `<ellipse rx="10" ry="30" cx="50" cy="30" fill="${i%2?a:b}" transform="rotate(${turn+36*i} 50 50)"/>`) + disc(50,50,16,c),
    () => `<g transform="rotate(${turn-50} 50 50)">` + many(9, i =>
      `<rect x="${-14+i*6}" y="${5+i*6}" width="${128-i*12}" height="145" rx="${62-i*6}" fill="${[a,b,c,bg][i%4]}"/>`) + "</g>",
    () => many(9, i => `<g transform="translate(${(i%3)*34} ${Math.floor(i/3)*34}) rotate(${90*((id+i*i)%4)} 17 17)">
      <path d="M0 0H34A34 34 0 0 1 0 34Z" fill="${[a,b,c][(i*7+Math.floor(i/3))%3]}"/>${disc(25,25,7,a)}</g>`),
    () => many(13, i => `<ellipse cx="50" cy="50" rx="18" ry="46" transform="rotate(${turn+i*9} 50 50)" stroke="${i<6?b:c}" stroke-width="1.7" fill="none"/>`) + disc(50,50,12,a),
    () => disc(38,45,37,b) + disc(64,58,34,a) + many(12, i =>
      `<path stroke="${c}" stroke-width="2.5" d="M0 ${30+i*5} Q50 ${80-i*6} 100 ${20+i*5}"/>`),
    () => many(10, i => disc(67-i*2,38+i*2,66-i*6,[a,bg,b,c][i%4])),
    () => disc(42,43,32,c) + many(8, i => `<path fill="${[b,a,bg][i%3]}" d="M-2 105V${70+i*7}L${(i*43+turn)%100} ${29+i*8}L104 ${63+i*6}V105Z"/>`),
  ][id%8]();
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100" width="500" height="500">
    <rect width="100" height="100" fill="${bg}"/><g transform="translate(${id%3===1?100:0} 0) scale(${id%3===1?-1:1} 1)">${art}</g></svg>`;
  const url = URL.createObjectURL(new Blob([svg], { type: "image/svg+xml" }));
  sleeves.set(id, url);
  return url;
}
