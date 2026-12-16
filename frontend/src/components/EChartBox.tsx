import React, { useEffect, useRef } from 'react';
import * as echarts from 'echarts/core';
import { BarChart, LineChart, PieChart, RadarChart, ScatterChart } from 'echarts/charts';
import {
  GridComponent,
  LegendComponent,
  MarkLineComponent,
  RadarComponent,
  TooltipComponent,
} from 'echarts/components';
import { CanvasRenderer } from 'echarts/renderers';
import type { EChartsCoreOption } from 'echarts/core';

echarts.use([
  LineChart,
  BarChart,
  PieChart,
  ScatterChart,
  RadarChart,
  GridComponent,
  TooltipComponent,
  LegendComponent,
  MarkLineComponent,
  RadarComponent,
  CanvasRenderer,
]);

export type ChartOption = EChartsCoreOption;

interface Props {
  option: ChartOption;
  className?: string;
  height?: number | string;
  onChartClick?: (params: any) => void;
}

function getSeriesSignature(opt: ChartOption): string {
  const raw = (opt as any)?.series;
  const list = Array.isArray(raw) ? raw : raw ? [raw] : [];
  return list
    .map((s: any, idx: number) => `${s?.type || ''}:${s?.id || s?.name || idx}:${s?.yAxisIndex ?? ''}:${s?.stack || ''}`)
    .join('|');
}

export const EChartBox: React.FC<Props> = ({ option, className = '', height = 260, onChartClick }) => {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<echarts.ECharts | null>(null);
  const sigRef = useRef<string>('');
  const clickHandlerRef = useRef(onChartClick);
  clickHandlerRef.current = onChartClick;

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const chart = echarts.init(el, undefined, { renderer: 'canvas' });
    chartRef.current = chart;
    sigRef.current = '';
    chart.on('click', (params) => {
      clickHandlerRef.current?.(params);
    });
    let rafId = 0;
    const ro = new ResizeObserver(() => {
      if (rafId) cancelAnimationFrame(rafId);
      rafId = requestAnimationFrame(() => {
        chartRef.current?.resize();
      });
    });
    ro.observe(el);
    return () => {
      if (rafId) cancelAnimationFrame(rafId);
      ro.disconnect();
      chart.dispose();
      chartRef.current = null;
    };
  }, []);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    const nextSig = getSeriesSignature(option);
    const structureChanged = !sigRef.current || sigRef.current !== nextSig;
    sigRef.current = nextSig;
    // Routine live refreshes merge data to preserve user legend toggles; dimension switches replace cleanly
    chart.setOption(option, { notMerge: structureChanged, lazyUpdate: true });
  }, [option]);

  return <div ref={containerRef} className={`w-full ${className}`} style={{ height }} />;
};
