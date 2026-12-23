import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { ComparisonPage } from '@/pages/ComparisonPage';
import { createRecordedSource } from '@/source/recorded';
import './styles.css';

const source = createRecordedSource();
const rootElement = document.getElementById('root');

if (!rootElement) {
  throw new Error('The #root element is missing from index.html');
}

createRoot(rootElement).render(
  <StrictMode>
    <ComparisonPage source={source} />
  </StrictMode>,
);
