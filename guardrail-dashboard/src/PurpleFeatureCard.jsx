import React from 'react';

export default function PurpleFeatureCard({ title, description, children }) {
  return (
    <section className="console-panel">
      <header>
        <h2 className="console-heading">{title}</h2>
        {description && <p className="console-description">{description}</p>}
      </header>
      {children}
    </section>
  );
}
