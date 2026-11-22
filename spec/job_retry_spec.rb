
#
# Specifying in-window retries for rufus-scheduler
#

require 'spec_helper'


class SpecRetriableError < StandardError
  include Rufus::Scheduler::RetriableError
end


describe Rufus::Scheduler::JobRetry do

  before :each do

    @taoe = Thread.abort_on_exception
    Thread.abort_on_exception = false

    @ose = $stderr
    $stderr = StringIO.new

    @base = EtOrbi::EoTime.make(Time.utc(2026, 11, 22, 9, 0, 0))
    @now = @base

    @scheduler = Rufus::Scheduler.new(frequency: 0.05, max_work_threads: 1)
    @scheduler.clock = -> { @now }
    @scheduler.pause
      # freeze the scheduler loop; the examples drive the clock by hand
  end

  after :each do

    @scheduler.shutdown

    Thread.abort_on_exception = @taoe
    $stderr = @ose
  end

  def every_job(opts={}, &block)

    block ||= proc { :ok }

    @scheduler.schedule_every(
      '5m', { first: :now, retry: { in: '4m' } }.merge(opts), &block)
  end

  def run(job, time)

    job.send(:trigger_now, time)
  end

  def admit(entry, at)

    @now = at
    @scheduler.send(:process_retries)

    if entry.dispatched?
      job, _ = @scheduler.work_queue.pop(true)
      run(job, at)
    end
  end

  describe 'scheduling after a retriable error' do

    it 'queues one retry that stays inside the original window' do

      job = every_job { raise SpecRetriableError, 'boom' }

      run(job, @base)

      expect(job.attempts_for(@base)).to eq(1)

      entries = @scheduler.waiting_retries

      expect(entries.size).to eq(1)

      entry = entries.first

      expect(entry.window_time).to eq(@base)
      expect(entry.attempt).to eq(2)
      expect(entry.start_at).to eq(@base + 240)
      expect(entry.deadline).to eq(@base + 300)
      expect(entry.state).to eq(:waiting)
    end

    it 'does not retry a non-retriable error' do

      job = every_job { fail 'plain' }

      run(job, @base)

      expect(@scheduler.waiting_retries).to be_empty
      expect($stderr.string).to match(/plain/)
    end

    it 'does not schedule anything when retry is not configured' do

      job = every_job(retry: nil) { raise SpecRetriableError, 'boom' }

      run(job, @base)

      expect(@scheduler.waiting_retries).to be_empty
      expect(@scheduler.retry_entries).to be_empty
    end

    it 'accepts a retry_if predicate to decide retriability' do

      job =
        every_job(retry: { in: 0, retry_if: ->(j, e) { e.message == 'yes' } }) {
          fail 'yes'
        }

      run(job, @base)

      expect(@scheduler.waiting_retries.size).to eq(1)
    end
  end

  describe 'the window deadline' do

    it 'runs the retry admitted before the deadline' do

      calls = 0
      job = every_job { calls += 1; raise SpecRetriableError if calls == 1 }

      run(job, @base)
      entry = @scheduler.waiting_retries.first

      admit(entry, @base + 270) # 09:04:30, worker free before 09:05

      expect(entry.state).to eq(:succeeded)
      expect(calls).to eq(2)
      expect(job.attempts_for(@base)).to eq(2)
    end

    it 'does not run a retry admitted exactly at the deadline' do

      calls = 0
      job = every_job { calls += 1; raise SpecRetriableError }

      run(job, @base)
      entry = @scheduler.waiting_retries.first

      admit(entry, @base + 300) # 09:05: the whole hour point is excluded

      expect(entry.state).to eq(:expired)
      expect(calls).to eq(1)
      expect(@scheduler.retry_entries).to be_empty
    end

    it 'still runs a retry admitted one second before the deadline' do

      calls = 0
      job = every_job { calls += 1; raise SpecRetriableError if calls == 1 }

      run(job, @base)
      entry = @scheduler.waiting_retries.first

      admit(entry, @base + 299)

      expect(entry.state).to eq(:succeeded)
      expect(calls).to eq(2)
    end

    it 'gives the old window a terminal state when the worker is late' do

      job = every_job { raise SpecRetriableError }

      run(job, @base)
      entry = @scheduler.waiting_retries.first

      # the retry was meant to start at 09:04 but the only worker is
      # only available at 09:05
      admit(entry, @base + 300)

      expect(entry.terminal?).to eq(true)
      expect(entry.state).to eq(:expired)
      expect(entry.ended_at).to eq(@base + 300)
    end
  end

  describe 'duplicate errors' do

    it 'does not schedule more than one retry per window' do

      job = every_job { raise SpecRetriableError }

      run(job, @base)

      first = @scheduler.waiting_retries.first
      again =
        @scheduler.schedule_retry(
          job, @base, @base + 240, @base + 300, 2)

      expect(again).to eq(false)
      expect(@scheduler.waiting_retries.size).to eq(1)
      expect(@scheduler.waiting_retries.first).to eq(first)
    end
  end

  describe 'retry attempts' do

    it 'stops after the configured number and keeps the original window' do

      calls = 0
      job =
        every_job(retry: { in: 0, attempts: 2 }) {
          calls += 1
          raise SpecRetriableError
        }

      run(job, @base) # attempt 1 fails -> attempt 2 queued

      expect(job.attempts_for(@base)).to eq(1)

      entry2 = @scheduler.waiting_retries.first
      expect(entry2.attempt).to eq(2)

      admit(entry2, @base + 10) # attempt 2 fails -> attempt 3 queued

      expect(entry2.state).to eq(:failed)

      entry3 = @scheduler.waiting_retries.first

      expect(entry3.attempt).to eq(3)
      expect(entry3.window_time).to eq(@base)
      expect(entry3.deadline).to eq(@base + 300)

      admit(entry3, @base + 20) # attempt 3 fails -> exhausted

      expect(entry3.state).to eq(:failed)
      expect(@scheduler.waiting_retries).to be_empty
      expect(calls).to eq(3)
      expect(job.attempts_for(@base)).to eq(3)
    end
  end

  describe 'a late success of the original window' do

    it 'voids the retry still waiting for that window' do

      calls = 0
      job = every_job { calls += 1; raise SpecRetriableError if calls == 1 }

      run(job, @base)
      entry = @scheduler.waiting_retries.first

      job.handle_window_success(@base)

      expect(entry.state).to eq(:cancelled)
      expect(@scheduler.waiting_retries).to be_empty
    end

    it 'voids a retry already queued but not yet admitted' do

      calls = 0
      job = every_job { calls += 1; raise SpecRetriableError if calls == 1 }

      run(job, @base)
      entry = @scheduler.waiting_retries.first

      @now = @base + 270
      @scheduler.send(:process_retries)

      expect(entry.dispatched?).to eq(true)

      job.handle_window_success(@base)

      popped, _ = @scheduler.work_queue.pop(true)
      run(popped, @now)

      expect(entry.state).to eq(:cancelled)
      expect(calls).to eq(1)
    end
  end

  describe 'the next planned window' do

    it 'is not counted as an attempt of the old window' do

      job = every_job { raise SpecRetriableError }

      run(job, @base)

      old_window = @base
      next_window = @base + 300 # 09:05

      expect(job.attempts_for(old_window)).to eq(1)
      expect(job.attempts_for(next_window)).to eq(0)

      entry =
        @scheduler.schedule_retry(
          job, next_window, @base + 540, @base + 600, 1)

      expect(entry.window_time).to eq(next_window)
      expect(entry.window_time).not_to eq(old_window)
      expect(entry.attempt).to eq(1)
    end

    it 'delivers only its own window when it comes due' do

      job = every_job { :ok }

      old_entry =
        @scheduler.schedule_retry(
          job, @base, @base + 240, @base + 300, 2)
      next_entry =
        @scheduler.schedule_retry(
          job, @base + 300, @base + 300, @base + 600, 1)

      @now = @base + 300
      @scheduler.send(:process_retries)

      expect(old_entry.state).to eq(:expired)
      expect(next_entry.state).to eq(:dispatched)

      queued, _ = @scheduler.work_queue.pop(true)

      expect(queued).to eq(next_entry)
    end

    it 'keeps the regular periodic schedule untouched by retries' do

      calls = 0
      job = every_job { calls += 1; raise SpecRetriableError if calls == 1 }

      next_time_before = job.next_time

      run(job, @base)
      entry = @scheduler.waiting_retries.first
      admit(entry, @base + 270)

      expect(job.next_time).to eq(next_time_before)
    end
  end

  describe 'callbacks' do

    it 'delivers one start and one completion receipt per admitted retry' do

      receipts = []
      def @scheduler.on_retry_start(e); (@r ||= []) << [:start, e.attempt]; end
      def @scheduler.on_retry_complete(e); (@r ||= []) << [:complete, e.state]; end
      @scheduler.instance_variable_set(:@r, receipts)

      calls = 0
      job = every_job { calls += 1; raise SpecRetriableError if calls == 1 }

      run(job, @base)
      entry = @scheduler.waiting_retries.first

      admit(entry, @base + 270)

      expect(receipts).to eq([[:start, 2], [:complete, :succeeded]])
    end

    it 'delivers a completion receipt with a terminal state for an expiry' do

      receipts = []
      def @scheduler.on_retry_start(e); (@r ||= []) << [:start, e.attempt]; end
      def @scheduler.on_retry_complete(e); (@r ||= []) << [:complete, e.state]; end
      @scheduler.instance_variable_set(:@r, receipts)

      job = every_job { raise SpecRetriableError }

      run(job, @base)
      entry = @scheduler.waiting_retries.first

      admit(entry, @base + 300)

      expect(receipts).to eq([[:complete, :expired]])
      expect(entry.started_at).to eq(nil)
      expect(entry.ended_at).to eq(@base + 300)
      expect(@scheduler.waiting_retries).to be_empty
    end

    it 'records when an admitted retry actually started and ended' do

      job = every_job { :ok }

      entry =
        @scheduler.schedule_retry(
          job, @base, @base, @base + 300, 2)

      admit(entry, @base + 270)

      expect(entry.started_at).to eq(@base + 270)
      expect(entry.ended_at).to eq(@base + 270)
    end
  end
end

describe Rufus::Scheduler, 'in-window retry (live)' do

  before :each do

    @taoe = Thread.abort_on_exception
    Thread.abort_on_exception = false

    @ose = $stderr
    $stderr = StringIO.new

    @scheduler = Rufus::Scheduler.new(frequency: 0.05, max_work_threads: 1)
  end

  after :each do

    @scheduler.shutdown

    Thread.abort_on_exception = @taoe
    $stderr = @ose
  end

  it 'recovers through a retry before the window closes' do

    calls = 0

    @scheduler.schedule_every(
      '10s', first: :now, retry: { in: '0.2s' }
    ) do
      calls += 1
      raise SpecRetriableError, 'boom' if calls == 1
    end

    wait_until { calls == 2 }

    expect(@scheduler.waiting_retries).to be_empty
    expect(@scheduler.retry_entries).to be_empty
  end

  it 'leaves the no-retry behaviour unchanged' do

    calls = 0

    @scheduler.schedule_every('10s', first: :now) do
      calls += 1
      raise SpecRetriableError, 'boom'
    end

    sleep 0.5

    expect(calls).to eq(1)
    expect(@scheduler.retry_entries).to be_empty
    expect($stderr.string).to match(/boom/)
  end
end
