import React from 'react';
import { render } from '@testing-library/react';
import { Area, AreaChart, Bar, BarChart, Cell, Legend, Line, LineChart, Pie, PieChart, Tooltip, XAxis } from 'recharts';
import { describe, expect, it } from 'vitest';
import { keepSeriesOrder } from '../lib/charts';
import { legendLabels } from './fixtures';

/**
 * Recharts 3.x + React 19 compatibility guard: verifies that Fragment-wrapped
 * `LineChart`, keyed-`React.Fragment` `BarChart` series, and data-`fill`
 * `PieChart` slices render cleanly under React 19. Recharts 3 registers series
 * through context, so only the Fragment-wrapped `<Cell>` case below exercises
 * `react-is`: it fails if `react-is` stops matching the installed React major.
 */
const DATA = [
  { x: 'a', y: 1, z: 2 },
  { x: 'b', y: 3, z: 4 },
];

describe('Recharts <-> React compatibility', () => {
  it('renders LineChart series nested inside a Fragment', () => {
    const { container } = render(
      <LineChart width={400} height={200} data={DATA}>
        <XAxis dataKey="x" />
        <Line dataKey="y" isAnimationActive={false} />
        <>
          <Line dataKey="z" isAnimationActive={false} />
        </>
      </LineChart>,
    );
    expect(container.querySelectorAll('.recharts-line')).toHaveLength(2);
  });

  it('renders BarChart series nested inside a keyed React.Fragment', () => {
    const { container } = render(
      <BarChart width={400} height={200} data={DATA}>
        <XAxis dataKey="x" />
        {['y', 'z'].map((key) => (
          <React.Fragment key={key}>
            <Bar dataKey={key} isAnimationActive={false} />
          </React.Fragment>
        ))}
      </BarChart>,
    );
    expect(container.querySelectorAll('.recharts-bar')).toHaveLength(2);
  });

  it('renders PieChart slice colors from data fill attributes without deprecated Cell', () => {
    const pieData = [
      { name: 'Brokers', value: 60, fill: '#0d9488' },
      { name: 'Cash', value: 40, fill: '#3b82f6' },
    ];
    const { container } = render(
      <PieChart width={300} height={200}>
        <Pie data={pieData} dataKey="value" nameKey="name" isAnimationActive={false} />
      </PieChart>,
    );
    const sectors = Array.from(container.querySelectorAll('.recharts-pie-sector path'));
    expect(sectors).toHaveLength(2);
    expect(sectors.map((el) => el.getAttribute('fill'))).toEqual(['#0d9488', '#3b82f6']);
  });

  it('unwraps Fragment-wrapped Cells, which needs a react-is matching the installed React', () => {
    const { container } = render(
      <PieChart width={300} height={200}>
        <Pie data={DATA} dataKey="y" nameKey="x" isAnimationActive={false}>
          <>
            <Cell fill="#0d9488" />
            <Cell fill="#3b82f6" />
          </>
        </Pie>
      </PieChart>,
    );
    const sectors = Array.from(container.querySelectorAll('.recharts-pie-sector path'));
    expect(sectors.map((el) => el.getAttribute('fill'))).toEqual(['#0d9488', '#3b82f6']);
  });

  it('keepSeriesOrder keeps legend and tooltip entries in declaration order', () => {
    const { container } = render(
      <AreaChart width={300} height={200} data={DATA}>
        <XAxis dataKey="x" />
        <Tooltip defaultIndex={0} itemSorter={keepSeriesOrder} />
        <Legend itemSorter={keepSeriesOrder} />
        <Area dataKey="z" name="p90" isAnimationActive={false} />
        <Area dataKey="y" name="p10" isAnimationActive={false} />
      </AreaChart>,
    );
    expect(legendLabels(container)).toEqual(['p90', 'p10']);
    const tooltipNames = Array.from(container.querySelectorAll('.recharts-tooltip-item-name'));
    expect(tooltipNames.map((el) => el.textContent)).toEqual(['p90', 'p10']);
  });
});
