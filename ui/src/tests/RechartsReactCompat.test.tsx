import React from 'react';
import { render } from '@testing-library/react';
import { Bar, BarChart, Line, LineChart, Pie, PieChart, XAxis } from 'recharts';
import { describe, expect, it } from 'vitest';

/**
 * Recharts 3.x + React 19 compatibility guard: verifies that Fragment-wrapped
 * `LineChart`, keyed-`React.Fragment` `BarChart` series, and data-`fill`
 * `PieChart` slices render cleanly under React 19 (with explicit `react-is`
 * matching React 19 in `ui/package.json`).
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
});
