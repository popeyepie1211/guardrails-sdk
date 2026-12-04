/** @type {import('tailwindcss').Config} */
export default {
  content: [
    "./index.html",
    "./src/**/*.{js,ts,jsx,tsx}",
  ],
  theme: {
    extend: {
      colors: {
        console: {
          text: 'var(--text)',
          muted: 'var(--muted)',
          surface: 'var(--surface)',
          line: 'var(--line)',
          accent: 'var(--accent)',
          critical: 'var(--critical)',
        },
        slate: {
          950: '#020617',
          900: '#0f172a',
          800: '#1e293b',
        }
      }
    },
  },
  plugins: [],
}
