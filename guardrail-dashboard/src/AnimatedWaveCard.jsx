import React from 'react';

export default function AnimatedWaveCard({ title, value, icon, sub, tone = 'accent' }) {
  return (
    <article className="e-card" data-tone={tone} aria-label={title}>
      <div className="icon-container" aria-hidden="true">{icon}</div>
      <div className="title">{title}</div>
      <div className="value">{value}</div>
      <div className="sub">{sub}</div>
    </article>
  );
}
