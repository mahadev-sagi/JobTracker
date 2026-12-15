import { FormEvent, useState } from 'react';
import axios from 'axios';
import { Loader2, Sparkles } from 'lucide-react';
import * as api from '../../services/api';
import type { AssistantAnswer, AssistantCitation } from '../../types';

const MAX_LENGTH = 1000;

/** Map a failed request to a message the user can act on. */
const errorMessage = (err: unknown): string => {
  if (axios.isAxiosError(err)) {
    const status = err.response?.status;
    if (status === 429) return "You're asking too fast, try again in a minute";
    if (status === 503) {
      const detail = err.response?.data?.detail;
      return typeof detail === 'string' && detail
        ? detail
        : 'The assistant is unavailable right now. Please try again.';
    }
  }
  return 'Something went wrong asking the assistant. Please try again.';
};

const Citation = ({ citation }: { citation: AssistantCitation }) => {
  const label = `${citation.type}: ${citation.title}`;
  // The app has no per-application route; the only handle is the card on the
  // board. Cards exist just for pipeline statuses, so fall back to plain text
  // when the application is not on the page.
  const target =
    citation.type === 'application'
      ? document.getElementById(`application-${citation.id}`)
      : null;
  if (target) {
    return (
      <button
        type="button"
        onClick={() => target.scrollIntoView({ behavior: 'smooth', block: 'center' })}
        className="text-blue-600 dark:text-blue-400 hover:underline text-left"
      >
        {label}
      </button>
    );
  }
  return <span>{label}</span>;
};

const AskPanel = () => {
  const [question, setQuestion] = useState('');
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<AssistantAnswer | null>(null);
  const [error, setError] = useState<string | null>(null);

  const canSubmit = !loading && question.trim().length > 0;

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!canSubmit) return;
    setLoading(true);
    setError(null);
    setResult(null);
    try {
      setResult(await api.askAssistant(question.trim()));
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setLoading(false);
    }
  };

  return (
    <section
      aria-label="Ask the assistant"
      className="mb-6 bg-white dark:bg-zinc-900 rounded-xl p-5 shadow-sm border border-gray-100 dark:border-zinc-800"
    >
      <h2 className="flex items-center text-lg font-bold text-gray-900 dark:text-white mb-3">
        <Sparkles className="w-5 h-5 mr-2 text-blue-500" />
        Ask
      </h2>
      <form onSubmit={handleSubmit} className="flex gap-2">
        <input
          type="text"
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          maxLength={MAX_LENGTH}
          placeholder="Ask about your applications and emails..."
          aria-label="Question"
          className="flex-1 px-3 py-2 text-sm rounded-md border border-gray-300 dark:border-zinc-700 bg-white dark:bg-zinc-950 text-gray-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-blue-500"
        />
        <button
          type="submit"
          disabled={!canSubmit}
          className="inline-flex items-center px-4 py-2 text-sm font-medium rounded-md shadow-sm text-white bg-blue-600 hover:bg-blue-700 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-blue-500 transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
        >
          {loading && <Loader2 className="w-4 h-4 mr-2 animate-spin" />}
          {loading ? 'Asking...' : 'Ask'}
        </button>
      </form>

      {error && (
        <div
          role="alert"
          className="mt-3 p-3 rounded-lg border border-red-200 dark:border-red-900 bg-red-50 dark:bg-red-950/40 text-sm text-red-800 dark:text-red-200"
        >
          {error}
        </div>
      )}

      {result && (
        <div className="mt-4">
          {/* Plain text only: the answer can contain text derived from emails. */}
          <p
            data-testid="assistant-answer"
            className="text-sm text-gray-900 dark:text-gray-100 whitespace-pre-wrap"
          >
            {result.answer}
          </p>
          {result.citations.length > 0 && (
            <div className="mt-3">
              <p className="text-xs font-medium text-gray-500 dark:text-gray-400 mb-1">
                Sources
              </p>
              <ul className="text-sm text-gray-700 dark:text-gray-300 space-y-1 list-disc list-inside">
                {result.citations.map((c) => (
                  <li key={`${c.type}:${c.id}`}>
                    <Citation citation={c} />
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}
    </section>
  );
};

export default AskPanel;
