import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import './evaluation.css';
import { EvaluationPage } from './EvaluationPage';

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <EvaluationPage search={window.location.search} />
  </StrictMode>,
);
