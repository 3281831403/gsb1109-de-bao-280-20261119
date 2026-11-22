
class Rufus::Scheduler::Job

  EoTime = ::EtOrbi::EoTime

  #
  # Used by Job#kill
  #
  class KillSignal < StandardError; end

  attr_reader :id
  attr_reader :opts
  attr_reader :original
  attr_reader :scheduled_at
  attr_reader :last_time
  attr_reader :unscheduled_at
  attr_reader :tags
  attr_reader :locals
  attr_reader :count
  attr_reader :last_work_time
  attr_reader :mean_work_time

  attr_accessor :name

  # next trigger time
  #
  attr_accessor :next_time

  # previous "next trigger time"
  #
  attr_accessor :previous_time

  # anything with a #call(job[, timet]) method,
  # what gets actually triggered
  #
  attr_reader :callable

  # a reference to the instance whose call method is the @callable
  #
  attr_reader :handler

  # Default, core, implementation has no effect. Repeat jobs do override it.
  #
  def resume_discard_past=(v); end

  def initialize(scheduler, original, opts, block)

    @scheduler = scheduler
    @original = original
    @opts = opts

    @handler = block

    @callable =
      if block.respond_to?(:arity)
        block
      elsif block.respond_to?(:call)
        block.method(:call)
      elsif block.is_a?(Class)
        @handler = block.new
        @handler.method(:call) rescue nil
      else
        nil
      end

    @scheduled_at = EoTime.now
    @unscheduled_at = nil
    @last_time = nil

    @discard_past = opts[:discard_past]

    @locals = opts[:locals] || opts[:l] || {}
    @local_mutex = Mutex.new

    @id = determine_id
    @name = opts[:name] || opts[:n]

    fail(
      ArgumentError, 'missing block or callable to schedule', caller[2..-1]
    ) unless @callable

    @tags = Array(opts[:tag] || opts[:tags]).collect { |t| t.to_s }

    @count = 0
    @last_work_time = 0.0
    @mean_work_time = 0.0

    @window_mutex = Mutex.new
    @window_attempts = {}
    @window_succeeded = {}

    @retry_config = parse_retry_config(opts[:retry])

    # tidy up options

    if @opts[:allow_overlap] == false || @opts[:allow_overlapping] == false
      @opts[:overlap] = false
    end
    if m = @opts[:mutex]
      @opts[:mutex] = Array(m)
    end
  end

  alias job_id id

  def source_location

    @callable.source_location
  end
  alias location source_location

  # Returns true if the job is scheduled in the past.
  # Used for OneTimeJob when discard_past == true
  #
  def past?

    false # by default
  end

  # Will fail with an ArgumentError if the job frequency is higher than
  # the scheduler frequency.
  #
  def check_frequency

    # this parent implementation never fails
  end

  def trigger(time)

    @previous_time = @next_time
    set_next_time(time)

    do_trigger(time)
  end

  # Trigger the job right now, off of its schedule.
  #
  # Done in collaboration with Piavka in
  # https://github.com/jmettraux/rufus-scheduler/issues/214
  #
  def trigger_off_schedule(time=EoTime.now)

    do_trigger(time)
  end

  def unschedule

    @unscheduled_at = EoTime.now
  end

  def threads

    Thread.list.select { |t| t[:rufus_scheduler_job] == self }
  end

  # Kills all the threads this Job currently has going on.
  #
  def kill

    threads.each { |t| t.raise(KillSignal) }
  end

  def running?

    threads.any?
  end

  def scheduled?

    @scheduler.scheduled?(self)
  end

  def []=(key, value)

    @local_mutex.synchronize { @locals[key] = value }
  end

  def [](key)

    @local_mutex.synchronize { @locals[key] }
  end

  def has_key?(key)

    @local_mutex.synchronize { @locals.has_key?(key) }
  end
  alias key? has_key?

  def keys; @local_mutex.synchronize { @locals.keys }; end
  def values; @local_mutex.synchronize { @locals.values }; end
  def entries; @local_mutex.synchronize { @locals.entries }; end

  #def hash
  #  self.object_id
  #end
  #def eql?(o)
  #  o.class == self.class && o.hash == self.hash
  #end
    #
    # might be necessary at some point

  def next_times(count)

    next_time ? [ next_time ] : []
  end

  # Number of attempts (original run plus retries) started so far for a
  # given scheduled window.
  #
  def attempts_for(window_time)

    @window_mutex.synchronize { (@window_attempts[window_time.to_f] || 0) }
  end

  # The end of the window a scheduled time belongs to. Retries may only
  # start before this point. Defaults to nil (no deadline); periodic
  # jobs override it.
  #
  def window_deadline_for(window_time)

    nil
  end

  # Invokes the callable with the given time, without rescuing. Used by
  # the retry path so JobRetry can own error reporting once.
  #
  def invoke_callable(time)

    args = [ self, time ][0, @callable.arity]

    @scheduler.around_trigger(self) do
      @callable.call(*args)
    end
  end

  # Runs a retry attempt on behalf of a JobRetry entry. Exceptions are
  # left to propagate so the entry reports them exactly once. Returns
  # :ran when the callable ran, :skipped when the window already succeeded.
  #
  def do_retry_call(entry, time)

    window_time = entry.window_time

    return :skipped if window_succeeded?(window_time)

    bump_attempt(window_time)

    begin

      invoke_callable(time)

      handle_window_success(window_time)

      :ran

    rescue StandardError => se

      raise if se.is_a?(KillSignal)

      handle_retry_error(entry, se)

      raise
    end
  end

  # Decides whether another in-window retry follows a failed attempt.
  #
  def handle_retry_error(entry, error)

    return unless retriable?(error)
    return if window_succeeded?(entry.window_time)

    maybe_schedule_retry(
      entry.window_time, error, entry.deadline)
  end

  # A window succeeded: any retry still waiting for it is now stale.
  #
  def handle_window_success(window_time)

    @window_mutex.synchronize do
      @window_succeeded[window_time.to_f] = true
    end

    @scheduler.cancel_window_retries(self, window_time)
  end

  def window_succeeded?(window_time)

    @window_mutex.synchronize { !! @window_succeeded[window_time.to_f] }
  end

  def retriable?(error)

    cfg = @retry_config or return false

    if m = cfg[:retry_if]
      m.call(self, error)
    else
      error.is_a?(Rufus::Scheduler::RetriableError)
    end
  end

  protected

  def parse_retry_config(o)

    return nil if o.nil? || o == false

    cfg =
      case o
      when true then {}
      when Integer then { attempts: o }
      when Hash then o
      else
        fail ArgumentError.new(
          "cannot accept :retry => #{o.inspect}")
      end

    {
      attempts: cfg[:attempts] || 1,
      in: Rufus::Scheduler.parse_in(cfg[:in] || 0),
      retry_if: cfg[:retry_if]
    }
  end

  def window_time_for(time)

    @previous_time || time
  end

  def bump_attempt(window_time)

    @window_mutex.synchronize do
      @window_attempts[window_time.to_f] =
        (@window_attempts[window_time.to_f] || 0) + 1
    end
  end

  # Drops the state of windows older than the one currently starting, so
  # the per-window hashes do not grow without bound. A window that still
  # has a live retry is left untouched.
  #
  def prune_window_state(window_time)

    key = window_time.to_f
    live = @scheduler.live_window_keys(self)

    @window_mutex.synchronize do
      @window_attempts.keys.each do |k|
        @window_attempts.delete(k) if k < key && ! live.include?(k)
      end
      @window_succeeded.keys.each do |k|
        @window_succeeded.delete(k) if k < key && ! live.include?(k)
      end
    end
  end

  # Schedules the first retry after the original window run failed with
  # a retriable error. A subsequent retry keeps the window deadline.
  #
  def maybe_schedule_retry(window_time, error, deadline=nil)

    return unless @retry_config
    return unless retriable?(error)
    return if attempts_for(window_time) > @retry_config[:attempts]

    start_at = @scheduler.now + @retry_config[:in]
    deadline ||= window_deadline_for(window_time)
    attempt = attempts_for(window_time) + 1

    @scheduler.schedule_retry(
      self, window_time, start_at, deadline, attempt)
  end

  # Calls the callable (usually a block) wrapped in this Job instance.
  #
  # Warning: error rescueing is the responsibity of the caller.
  #
  def call(do_rescue=false)

    do_call(EoTime.now, do_rescue)
  end

  public :call

  protected

  # Like #do_call but returns the intercepted StandardError (or nil when
  # the callable succeeded). KillSignal is re-raised so the caller can
  # decide what to do with it.
  #
  def do_call_collect(time, do_rescue)

    invoke_callable(time)

    nil

  rescue StandardError => se

    fail se unless do_rescue

    raise if se.is_a?(KillSignal)

    @scheduler.on_error(self, se)

    se
  end

  def do_call(time, do_rescue)

    do_call_collect(time, do_rescue)

    nil

  rescue KillSignal

    nil
  end

  def callback(meth, time)

    return true unless @scheduler.respond_to?(meth)

    arity = @scheduler.method(meth).arity
    args = [ self, time ][0, (arity < 0 ? 2 : arity)]

    @scheduler.send(meth, *args)
  end

  def compute_timeout

    if to = @opts[:timeout]
      Rufus::Scheduler.parse(to)
    else
      nil
    end
  end

  def mutex(m)

    m.is_a?(Mutex) ? m : (@scheduler.mutexes[m.to_s] ||= Mutex.new)
  end

  def do_trigger(time)

    return if (
      opts[:overlap] == false &&
      running?
    )
    return if (
      callback(:confirm_lock, time) &&
      callback(:on_pre_trigger, time)
    ) == false

    @count += 1

    if opts[:blocking]
      trigger_now(time)
    else
      trigger_queue(time)
    end
  end

  def trigger_now(time)

    ct = Thread.current

    t = EoTime.now
      # if there are mutexes, t might be really bigger than time

    ct[:rufus_scheduler_job] = self
    ct[:rufus_scheduler_time] = t
    ct[:rufus_scheduler_timeout] = compute_timeout

    @last_time = t

    if @retry_config

      window_time = window_time_for(time)

      prune_window_state(window_time)
      bump_attempt(window_time)

      error = do_call_collect(time, true)

      if error
        maybe_schedule_retry(window_time, error)
      else
        handle_window_success(window_time)
      end
    else

      do_call(time, true)
    end

  ensure

    @last_work_time =
      EoTime.now - ct[:rufus_scheduler_time]
    @mean_work_time =
      ((@count - 1) * @mean_work_time + @last_work_time) / @count

    post_trigger(time)

    ct[:rufus_scheduler_job] = nil
    ct[:rufus_scheduler_time] = nil
    ct[:rufus_scheduler_timeout] = nil
  end

  def post_trigger(time)

    set_next_time(time, true)
      # except IntervalJob instances, jobs will ignore this call

    callback(:on_post_trigger, time)
  end

  def start_work_thread

    thread =
      Thread.new do

        ct = Thread.current

        ct[:rufus_scheduler_job] = true
          # indicates that the thread is going to be assigned immediately

        ct[@scheduler.thread_key] = true
        ct[:rufus_scheduler_work_thread] = true

        loop do

          break if @scheduler.started_at == nil

          job, time = @scheduler.work_queue.pop

          break if job == :shutdown
          break if @scheduler.started_at == nil

          if job.unscheduled_at
            #
            # a retry entry takes care of its own cancellation inside
            # #trigger_now, so it is not skipped here
            #
            next unless job.is_a?(Rufus::Scheduler::JobRetry)
          end

          begin

            (job.opts[:mutex] || []).reduce(
              lambda { job.trigger_now(time) }
            ) do |b, m|
              lambda { mutex(m).synchronize { b.call } }
            end.call

          rescue KillSignal

            # simply go on looping
          end
        end
      end

    thread[@scheduler.thread_key] = true
    thread[:rufus_scheduler_work_thread] = true
      #
      # same as above (in the thead block),
      # but since it has to be done as quickly as possible.
      # So, whoever is running first (scheduler thread vs job thread)
      # sets this information

    thread
  end

  def trigger_queue(time)

    threads = @scheduler.work_threads

    vac = threads.select { |t| t[:rufus_scheduler_job] == nil }.size
    que = @scheduler.work_queue.size

    cur = threads.size
    max = @scheduler.max_work_threads

    start_work_thread if vac - que < 1 && cur < max

    @scheduler.work_queue << [ self, time ]
  end

  # Scheduler level < Job level < this resume()'s level
  #
  def discard_past?

    dp = @scheduler.discard_past
    dp = @discard_past if @discard_past != nil
    dp = @resume_discard_past if @resume_discard_past != nil

    dp
  end
end

