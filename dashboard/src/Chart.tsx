import { memo } from 'react'
import {
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'
import { chartRows, utc } from './data'
import type { Reading } from './data'
function Chart({
  rows,
  field,
  title,
  unit,
}: {
  rows: Reading[]
  field: string
  title: string
  unit: string
}) {
  return (
    <article className="panel chart">
      <div className="panel-head">
        <h3>{title}</h3>
        <span className="muted">{unit} · receipt UTC</span>
      </div>
      {rows.length ? (
        <ResponsiveContainer width="100%" height={190}>
          <LineChart
            data={chartRows(rows, field)}
            margin={{ top: 10, right: 12, bottom: 0, left: 0 }}
          >
            <CartesianGrid
              stroke="#263143"
              strokeDasharray="3 5"
              vertical={false}
            />
            <XAxis
              dataKey="time"
              type="number"
              domain={['dataMin', 'dataMax']}
              tickFormatter={(v) =>
                new Date(Number(v)).toISOString().slice(11, 19)
              }
              tick={{ fontSize: 10, fill: '#8394ab' }}
              minTickGap={45}
            />
            <YAxis
              width={48}
              tick={{ fontSize: 10, fill: '#8394ab' }}
              domain={([low, high]: readonly [number, number]) => [
                low - Math.max((high - low) * 0.1, 1),
                high + Math.max((high - low) * 0.1, 1),
              ]}
              tickFormatter={(value) => Number(value).toFixed(1)}
            />
            <Tooltip
              labelFormatter={(v) => utc(Number(v))}
              contentStyle={{
                background: '#111c2d',
                border: '1px solid #334155',
                borderRadius: 8,
              }}
            />
            <Line
              dataKey="value"
              name={`${title} (${unit})`}
              stroke="#65d6c2"
              dot={{ r: 2 }}
              strokeWidth={1.5}
              connectNulls={false}
              isAnimationActive={false}
            />
          </LineChart>
        </ResponsiveContainer>
      ) : (
        <p className="empty">No received telemetry in this window.</p>
      )}
    </article>
  )
}
export default memo(Chart)
