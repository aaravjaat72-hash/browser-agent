import {Img, Rect, Txt, makeScene2D} from '@motion-canvas/2d';
import {
  all,
  createRef,
  easeOutCubic,
  sequence,
  tween,
  waitFor,
} from '@motion-canvas/core';

export default makeScene2D(function* (view) {
  const S = (window as any).__STORY;
  const segs: {img: string; cap: string; dur: number; w: number; h: number}[] = S.segments;
  const total: number = S.total;
  const title: string = S.title;
  const N = segs.length;

  view.fill('#0b0e17');

  const imgs = segs.map(s => {
    const r = createRef<Img>();
    view.add(<Img ref={r} src={s.img} width={s.w} height={s.h} opacity={0} />);
    return r;
  });

  const cards = segs.map(s => {
    const r = createRef<Rect>();
    view.add(
      <Rect
        ref={r}
        opacity={0}
        y={400}
        maxWidth={620}
        radius={28}
        fill={'#101423ee'}
        stroke={'#ffffff22'}
        lineWidth={2}
        padding={[26, 30]}
        layout>
        <Txt
          fontSize={32}
          fill={'#f5f7ff'}
          textAlign={'center'}
          fontFamily={'Noto Sans Devanagari, sans-serif'}
          fontWeight={600}>
          {s.cap}
        </Txt>
      </Rect>,
    );
    return r;
  });

  const fg = createRef<Rect>();
  view.add(<Rect y={608} width={620} height={8} radius={4} fill={'#ffffff1e'} />);
  view.add(<Rect ref={fg} y={608} x={-310} width={0} height={8} radius={4} fill={'#ff7326'} />);

  const titleBg = createRef<Rect>();
  const titleTxt = createRef<Txt>();
  view.add(<Rect ref={titleBg} width={720} height={1280} fill={'#0b0e17'} opacity={0.94} />);
  view.add(
    <Txt
      ref={titleTxt}
      fontSize={46}
      fill={'#ffffff'}
      fontFamily={'Noto Sans Devanagari, sans-serif'}
      fontWeight={700}
      textAlign={'center'}
      maxWidth={600}
      textWrap>
      {title}
    </Txt>,
  );

  function* barFlow() {
    yield* tween(total, v => {
      fg().width(620 * v);
      fg().x(-310 + 310 * v);
    });
  }

  function* titleFlow() {
    yield* sequence(
      waitFor(1.4),
      all(
        tween(0.8, v => titleTxt().opacity(1 - v)),
        tween(0.8, v => titleBg().opacity(0.94 * (1 - v))),
      ),
    );
  }

  function* segFlow() {
    for (let i = 0; i < N; i++) {
      const d = segs[i].dur;
      const img = imgs[i]();
      const card = cards[i]();
      const s0 = i % 2 === 0 ? 1.04 : 1.2;
      const s1 = i % 2 === 0 ? 1.2 : 1.04;
      img.opacity(1);
      img.scale(s0);
      const fadePrev =
        i > 0 ? tween(0.6, v => imgs[i - 1]().opacity(1 - v)) : waitFor(0);
      const capIn = sequence(
        waitFor(0.25),
        all(
          tween(0.5, v => card.opacity(v)),
          tween(0.5, v => card.y(400 - 26 * easeOutCubic(v))),
        ),
      );
      const capOut = sequence(
        waitFor(Math.max(0.3, d - 0.45)),
        tween(0.4, v => card.opacity(1 - v)),
      );
      const zoom = tween(d, v => img.scale(s0 + (s1 - s0) * v));
      yield* all(zoom, fadePrev, capIn, capOut, waitFor(d));
    }
  }

  yield* all(barFlow(), titleFlow(), segFlow());
});
