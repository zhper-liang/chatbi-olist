import { useEffect, useRef, type CSSProperties } from 'react';
import * as echarts from 'echarts';

export interface EChartCanvasProps {
  option: echarts.EChartsCoreOption | Record<string, unknown>;
  height?: number | string;
  className?: string;
  style?: CSSProperties;
}

export function EChartCanvas({
  option,
  height = 320,
  className,
  style,
}: EChartCanvasProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const instanceRef = useRef<echarts.ECharts | null>(null);

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;

    const chart = echarts.init(el);
    instanceRef.current = chart;

    const observer = new ResizeObserver(() => {
      chart.resize();
    });
    observer.observe(el);

    return () => {
      observer.disconnect();
      chart.dispose();
      instanceRef.current = null;
    };
  }, []);

  useEffect(() => {
    instanceRef.current?.setOption(option as echarts.EChartsCoreOption, {
      notMerge: true,
    });
  }, [option]);

  return (
    <div
      ref={containerRef}
      className={className}
      style={{ width: '100%', height, ...style }}
    />
  );
}
