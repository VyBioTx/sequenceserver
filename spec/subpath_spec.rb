require 'spec_helper'

require 'rack/test'

# The interface is served under a subpath (default '/sequenceserver') so that
# it can be published next to other applications.
module SequenceServer
  RSpec.describe 'Subpath deployment' do
    ENV['RACK_ENV'] = 'test'
    include Rack::Test::Methods

    before do
      SequenceServer.init(database_dir: "#{__dir__}/database/v5/sample")
    end

    around do |example|
      original = ENV.fetch('SEQUENCESERVER_ROOT_PATH', nil)
      ENV['SEQUENCESERVER_ROOT_PATH'] = '/sequenceserver'
      example.run
    ensure
      if original.nil?
        ENV.delete('SEQUENCESERVER_ROOT_PATH')
      else
        ENV['SEQUENCESERVER_ROOT_PATH'] = original
      end
    end

    let('app') { SequenceServer.app }

    it 'serves the search page under the prefix' do
      get '/sequenceserver/'

      last_response.status.should == 200
      last_response.body.should include('/sequenceserver/css/app.min.css')
      last_response.body.should include('/sequenceserver/sequenceserver-search.min.js')
    end

    it 'serves static assets under the prefix' do
      get '/sequenceserver/css/app.min.css'

      last_response.status.should == 200
    end

    it 'serves searchdata.json under the prefix' do
      get '/sequenceserver/searchdata.json'

      last_response.status.should == 200
      JSON.parse(last_response.body).should include('database')
    end

    it 'redirects the bare prefix to its trailing slash form' do
      get '/sequenceserver'

      last_response.status.should == 302
      last_response.headers['location'].should end_with('/sequenceserver/')
    end

    it 'redirects the domain root to the prefix' do
      get '/'

      last_response.status.should == 302
      last_response.headers['location'].should end_with('/sequenceserver/')
    end

    it 'does not serve the app outside the prefix' do
      get '/searchdata.json'

      last_response.status.should == 404
    end

    context 'when SEQUENCESERVER_ROOT_PATH is empty' do
      around do |example|
        ENV['SEQUENCESERVER_ROOT_PATH'] = ''
        example.run
      end

      it 'keeps serving the app at the domain root' do
        get '/'
        last_response.status.should == 200

        get '/searchdata.json'
        last_response.status.should == 200
      end
    end
  end
end
