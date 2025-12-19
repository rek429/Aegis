import './App.css'

export default function App() {
  return (
    <main>
      <p className="eyebrow">AEGIS / Development foundation</p>
      <h1>Satellite ground control</h1>
      <p>
        The simulator and ground station are being developed. Live telemetry,
        spacecraft commands, and operator sign-in are not available yet.
      </p>
      <section aria-labelledby="foundation-title">
        <h2 id="foundation-title">Current foundation</h2>
        <ul>
          <li>Deterministic simulation clock</li>
          <li>Local ground-station configuration</li>
          <li>Build and verification tools</li>
        </ul>
      </section>
    </main>
  )
}
