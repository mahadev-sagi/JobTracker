import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { AxiosError } from 'axios';
import AskPanel from './AskPanel';
import type { AssistantAnswer } from '../../types';

// A plain function, not vi.fn(): the spy re-throws rejections as unhandled.
let impl: (q: string) => Promise<AssistantAnswer> = async () => ({ answer: '', citations: [], tool_calls: 0 });
const calls: string[] = [];
vi.mock('../../services/api', () => ({
  askAssistant: (q: string) => {
    calls.push(q);
    return impl(q);
  },
}));

const httpError = (status: number, data: unknown = {}) =>
  new AxiosError('fail', String(status), undefined, undefined, {
    status,
    data,
    statusText: '',
    headers: {},
    config: {} as never,
  });

const type = (text: string) =>
  fireEvent.change(screen.getByLabelText('Question'), { target: { value: text } });
const submit = () => screen.getByRole('button', { name: /ask/i });

describe('AskPanel', () => {
  beforeEach(() => { calls.length = 0; });

  it('renders the answer and citations', async () => {
    impl = async () => ({
      answer: 'Line one\nLine two',
      citations: [
        { type: 'application', id: 'a1', title: 'Acme - Engineer' },
        { type: 'email', id: 'e1', title: 'Interview invite' },
        { type: 'note', id: 'n1', title: 'Prep notes' },
      ],
      tool_calls: 1,
    });
    render(<AskPanel />);
    type('what is up?');
    fireEvent.click(submit());
    const answer = await screen.findByTestId('assistant-answer');
    expect(answer.textContent).toBe('Line one\nLine two');
    expect(screen.getByText(/Acme - Engineer/)).toBeInTheDocument();
    expect(screen.getByText(/Interview invite/)).toBeInTheDocument();
    expect(screen.getByText(/Prep notes/)).toBeInTheDocument();
    expect(calls).toEqual(['what is up?']);
  });

  it('shows loading and disables submit while waiting', async () => {
    let resolve!: (v: AssistantAnswer) => void;
    impl = () => new Promise((r) => (resolve = r));
    render(<AskPanel />);
    type('hello');
    fireEvent.click(submit());
    expect(await screen.findByText('Asking...')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /asking/i })).toBeDisabled();
    resolve({ answer: 'done', citations: [], tool_calls: 0 });
    await screen.findByText('done');
    expect(submit()).not.toBeDisabled();
  });

  it('shows the rate limit message on 429', async () => {
    impl = async () => { throw httpError(429); };
    render(<AskPanel />);
    type('q');
    fireEvent.click(submit());
    expect(await screen.findByRole('alert')).toHaveTextContent(
      "You're asking too fast, try again in a minute",
    );
  });

  it('shows the server detail on 503', async () => {
    const detail = 'The assistant is unavailable right now. Please try again.';
    impl = async () => { throw httpError(503, { detail }); };
    render(<AskPanel />);
    type('q');
    fireEvent.click(submit());
    expect(await screen.findByRole('alert')).toHaveTextContent(detail);
  });

  it('shows a generic message on other errors', async () => {
    impl = async () => { throw httpError(500); };
    render(<AskPanel />);
    type('q');
    fireEvent.click(submit());
    expect(await screen.findByRole('alert')).toHaveTextContent(/something went wrong/i);
  });

  it('cannot submit an empty question', () => {
    render(<AskPanel />);
    expect(submit()).toBeDisabled();
    type('   ');
    expect(submit()).toBeDisabled();
    const form = screen.getByLabelText('Question').closest('form') as HTMLFormElement;
    fireEvent.submit(form);
    expect(calls).toEqual([]);
  });

  it('renders HTML in the answer as text', async () => {
    const evil = '<script>alert(1)</script><b>bold</b>';
    impl = async () => ({ answer: evil, citations: [], tool_calls: 0 });
    const { container } = render(<AskPanel />);
    type('q');
    fireEvent.click(submit());
    await waitFor(() =>
      expect(screen.getByTestId('assistant-answer').textContent).toBe(evil),
    );
    expect(container.querySelector('script')).toBeNull();
    expect(container.querySelector('b')).toBeNull();
  });
});
