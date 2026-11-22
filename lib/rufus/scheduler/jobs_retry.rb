
#
# A retry of a failed scheduled window.
#
# A JobRetry belongs to a job and a given window time. It is created when
# a retriable error occurs, waits until its scheduled #start_at and is
# then handed to a work thread. The work thread re-checks the clock when
# it actually enters the handler: if the window #deadline has been
# reached (the deadline itself is excluded), the retry does not run and
# the window gets a definitive terminal state.
#
class Rufus::Scheduler::JobRetry

  EoTime = ::EtOrbi::EoTime

  TERMINAL_STATES = %i[
    succeeded failed expired cancelled
  ].freeze

  attr_reader :scheduler
  attr_reader :job
  attr_reader :window_time
  attr_reader :start_at
  attr_reader :deadline
  attr_reader :attempt
  attr_reader :state
  attr_reader :error
  attr_reader :started_at
  attr_reader :ended_at

  def initialize(scheduler, job, window_time, start_at, deadline, attempt)

    @scheduler = scheduler
    @job = job
    @window_time = window_time
    @start_at = start_at
    @deadline = deadline
    @attempt = attempt

    @state = :waiting
    @error = nil
    @started_at = nil
    @ended_at = nil
  end

  def state=(state)

    @state = state

    if TERMINAL_STATES.include?(state)
      @ended_at ||= @scheduler.now
    end
  end

  def waiting?

    @state == :waiting
  end

  def dispatched?

    @state == :dispatched
  end

  def terminal?

    TERMINAL_STATES.include?(@state)
  end

  # Mimics Job#unscheduled_at so the work thread loop can drop entries
  # whose job got unscheduled.
  #
  def unscheduled_at

    @job.unscheduled_at
  end

  # Mimics Job#opts so the work thread loop can apply job mutexes.
  #
  def opts

    @job.opts
  end

  # Called by the scheduler thread when the start time has come.
  #
  def dispatch(time)

    @scheduler.work_queue << [ self, time ]
  end

  # Called by a work thread. The admission decision is taken here, at
  # the time the handler is actually entered, not at queueing time.
  #
  def trigger_now(time)

    now = @scheduler.now

    if @job.unscheduled_at
      finish(:cancelled)
      return
    end

    # The deadline is excluded: at exactly the deadline the retry no
    # longer belongs to the old window.
    #
    if @deadline && now >= @deadline
      finish(:expired)
      return
    end

    # The original window (or an earlier retry) succeeded in the
    # meantime: this pending retry is void.
    #
    if @job.window_succeeded?(@window_time)
      finish(:cancelled)
      return
    end

    ct = Thread.current

    ct[:rufus_scheduler_job] = @job
    ct[:rufus_scheduler_time] = now
    ct[:rufus_scheduler_timeout] = @job.send(:compute_timeout)

    @state = :running
    @started_at = now

    @scheduler.retry_callback(:on_retry_start, self)

    begin

      outcome = @job.do_retry_call(self, now)

      @ended_at = @scheduler.now

      finish(outcome == :ran ? :succeeded : :cancelled)

    rescue Rufus::Scheduler::Job::KillSignal

      @ended_at = @scheduler.now
      finish(:cancelled)
      raise

    rescue StandardError => se

      @error = se
      @ended_at = @scheduler.now
      finish(:failed)
      @scheduler.on_error(@job, se)

    ensure

      ct[:rufus_scheduler_job] = nil
      ct[:rufus_scheduler_time] = nil
      ct[:rufus_scheduler_timeout] = nil
    end
  end

  def finish(state)

    return if terminal?

    self.state = state

    @scheduler.remove_retry(self)
    @scheduler.retry_callback(:on_retry_complete, self)
  end

  def to_h

    {
      job: @job,
      window_time: @window_time,
      start_at: @start_at,
      deadline: @deadline,
      attempt: @attempt,
      state: @state,
      error: @error,
      started_at: @started_at,
      ended_at: @ended_at
    }
  end
end
