import { useEffect, useState } from "react";

/** 每秒对齐整秒更新一次的本地时间（大屏时钟用，不依赖接口）。 */
export function useNow(): Date {
  const [now, setNow] = useState<Date>(() => new Date());

  useEffect(() => {
    let timer: number | undefined;
    const tick = () => {
      setNow(new Date());
      timer = window.setTimeout(tick, 1000 - (Date.now() % 1000) + 10);
    };
    timer = window.setTimeout(tick, 1000 - (Date.now() % 1000) + 10);
    return () => {
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, []);

  return now;
}
