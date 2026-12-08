import React from 'react';
import { render } from '@testing-library/react';
import { Bar, BarChart, Line, LineChart, XAxis } from 'recharts';
import { describe, expect, it } from 'vitest';

/**
 * Recharts 2.x flattens chart children with `react-is`'s `isFragment`. Its own
 * `react-is` dependency must match the installed React major: a stale `react-is`
 * (e.g. 18.x under React 19) does not recognize React 19's element symbol, so
 * series wrapped in a Fragment are silently dropped from the chart.
 * `ui/package.json` `overrides.recharts["react-is@18"] = "$react"` keeps them in
 * lockstep (the `@18` qualifier avoids npm 10 vs. npm 11 lockfile divergence on
 * hoisted `prop-types/node_modules/react-is`).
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
});
